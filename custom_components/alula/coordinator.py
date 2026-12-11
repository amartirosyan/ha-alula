"""DataUpdateCoordinator for the Alula integration."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN
from .fast_refresh import (
    COMMAND_TIMEOUT,
    CommandTracker,
    DelayPoller,
    FastRefresher,
    OptimisticHold,
)
from .pyalula import AlarmPanel, AlulaClient, ArmState
from .pyalula.client import AlulaApiError, AlulaAuthError, safe_error_text

_LOGGER = logging.getLogger(__name__)

# Seconds to wait for the panelStatus reply during a delay refresh.
DELAY_STATUS_WAIT = 1.5


class AlulaCoordinator(DataUpdateCoordinator[AlarmPanel]):
    """Polls the Alula REST API and refreshes zone state via WebSocket."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: AlulaClient,
        panel_id: str | None = None,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self._client = client
        self._panel_id = panel_id
        self._client.on_arm_state_change = self._on_arm_state_change
        self._client.on_ws_connect = self._on_ws_connect
        # One update at a time: the normal poll, a requested refresh and a
        # quick follow-up refresh must not overlap on the WebSocket.
        self._update_lock = asyncio.Lock()
        self._fast = FastRefresher(self.async_refresh, self._arm_state)
        # While an exit/entry delay runs, poll panelStatus + REST every ~5 s
        # (the panel does not push when the delay ends).
        self._client.on_panel_status = self._on_panel_status
        self._delay = DelayPoller(self._async_delay_refresh, self._delay_info)
        # Disarm ACK -> show disarmed at once; REST confirms (see OptimisticHold).
        self._client.on_disarm_reply = self._on_disarm_reply
        self._hold = OptimisticHold()
        self._command = CommandTracker()
        self._command_timer = None

    # ---- command in progress / optimistic disarm ---------------------------

    @property
    def command_in_progress(self) -> str | None:
        """'disarming' or 'arming' while a command waits for the panel."""
        return self._command.current

    @callback
    def async_begin_command(self, kind: str) -> None:
        self._command.begin(kind)
        if self._command_timer is not None:
            self._command_timer.cancel()
        self._command_timer = self.hass.loop.call_later(
            COMMAND_TIMEOUT + 0.1, self._command_timed_out
        )
        self.async_update_listeners()

    @callback
    def async_end_command(self, kind: str | None = None) -> None:
        if self._command.end(kind):
            if self._command_timer is not None:
                self._command_timer.cancel()
                self._command_timer = None
            self.async_update_listeners()

    @callback
    def _command_timed_out(self) -> None:
        self._command_timer = None
        if self._command.end():
            _LOGGER.info(
                "Alula command got no panel ACK/NAK within %.0f s", COMMAND_TIMEOUT
            )
            self.async_update_listeners()

    def _status_marker(self):
        status = self._client.panel_status
        return status.status_version if status is not None else None

    @callback
    def _on_disarm_reply(self, cmdrsp: str, reasons: str) -> None:
        """Panel answered a disarm. ACK: disarmed now. NAK: keep the state."""
        if self._command_timer is not None:
            self._command_timer.cancel()
            self._command_timer = None
        self._command.end("disarming")
        if cmdrsp == "ack":
            self._hold.set(ArmState.DISARMED, self._status_marker())
            data = self.data
            if data is not None:
                data.arm_state = ArmState.DISARMED
                # Listeners write state now; the refresh burst confirms.
                self.async_set_updated_data(data)
                return
        else:
            _LOGGER.info("Alula disarm NAK: %s", reasons or "no reason given")
        self.async_update_listeners()

    def _apply_hold(self, panel: AlarmPanel) -> AlarmPanel:
        status = self._client.panel_status
        if (
            self._hold.active
            and status is not None
            and status.arming_level == 1
            and not status.in_delay
        ):
            # A newer panelStatus that says disarmed agrees with the hold.
            self._hold.rebase(status.status_version)
        panel.arm_state = self._hold.apply(panel.arm_state, self._status_marker())
        return panel

    def _delay_info(self) -> tuple[float, float] | None:
        status = self._client.panel_status
        if status is None or not status.in_delay or status.delay_timer <= 0:
            return None
        return (status.started_at, float(status.delay_timer))

    @callback
    def async_update_listeners(self) -> None:
        super().async_update_listeners()
        self._delay.ensure()

    @callback
    def _on_panel_status(self) -> None:
        """New panelStatus version pushed: re-derive state now, then refresh."""
        data = self.data
        if data is not None:
            data.apply_status(self._client.panel_status, time.time())
            self._apply_hold(data)
            self.async_set_updated_data(data)
        self.hass.async_create_task(self.async_request_refresh())

    async def _async_delay_refresh(self) -> None:
        """Light refresh during a delay: panelStatus + REST, zones kept.

        REST still runs when the WebSocket is down so the arm state updates.
        """
        async with self._update_lock:
            try:
                await self._client.request_panel_status()
                await asyncio.sleep(DELAY_STATUS_WAIT)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.debug(
                    "Alula delay panelStatus failed: %s", safe_error_text(err)
                )
            try:
                panel = await self._client.get_panel_status(panel_id=self._panel_id)
            except Exception as err:
                _LOGGER.debug("Alula delay refresh failed: %s", safe_error_text(err))
                return
        self.async_set_updated_data(self._apply_hold(panel))

    def _arm_state(self):
        # The REST reading, so an optimistic disarm does not end the burst
        # before REST confirms it.
        data = self.data
        if data is None:
            return None
        rest = getattr(data, "rest_state", None)
        return rest if rest is not None else getattr(data, "arm_state", None)

    @callback
    def async_burst_refresh(self) -> None:
        """Refresh a few times soon after a command (debounced)."""
        self._fast.trigger()

    async def async_shutdown(self) -> None:
        self._fast.cancel()
        self._delay.cancel()
        if self._command_timer is not None:
            self._command_timer.cancel()
            self._command_timer = None
        self._client.on_ws_connect = None
        await super().async_shutdown()

    @callback
    def _on_ws_connect(self) -> None:
        """A dropped socket is up again; refresh zones without waiting for the poll."""
        self.hass.async_create_task(self.async_request_refresh())

    def _on_arm_state_change(self) -> None:
        """Called by the client when a keypad push indicates an arm state transition."""
        self.hass.async_create_task(self.async_request_refresh())

    async def _async_update_data(self) -> AlarmPanel:
        """Fetch fresh panel + zone data."""
        async with self._update_lock:
            return await self._async_fetch()

    async def _async_fetch(self) -> AlarmPanel:
        """REST arm state first. A dead socket must not fail that poll."""
        try:
            # Poll arm state via REST (also caches panel ID needed for WS)
            panel = await self._client.get_panel_status(panel_id=self._panel_id)
        except AlulaAuthError as err:
            raise UpdateFailed(f"Alula authentication failed: {err}") from err
        except AlulaApiError as err:
            # Transport failures already dropped the socket inside the client.
            raise UpdateFailed(f"Alula API error: {err}") from err
        except Exception as err:
            await self._client.recover_after_failure()
            raise UpdateFailed(f"Unexpected error: {err}") from err

        try:
            await self._refresh_zones(panel)
        except asyncio.CancelledError:
            raise
        except Exception as err:
            # Failing the whole update here is what left every entity
            # unavailable after a closing WebSocket. Keep the REST snapshot.
            _LOGGER.warning(
                "Alula realtime refresh failed; REST state kept: %s",
                safe_error_text(err),
            )
            self._client.drop_failed_socket()

        panel.apply_status(self._client.panel_status, time.time())
        return self._apply_hold(panel)

    async def _refresh_zones(self, panel: AlarmPanel) -> None:
        """Zone and delay state over the WebSocket. Raises if that read fails."""
        if not self._client.ws_connected:
            await self._client.connect_ws()
        if not self._client.ws_connected:
            return
        # panelStatus reply lands while the zone read waits for its responses.
        await self._client.request_panel_status(device_id=panel.id)
        panel.zones = await self._client.fetch_zone_statuses(device_id=panel.id)
