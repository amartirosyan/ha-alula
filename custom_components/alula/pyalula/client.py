"""AlulaClient — async client for the Alula alarm panel API.

Authentication:  OAuth2 password grant  →  POST /oauth/token
Panel state:     REST polling            →  GET /rest/v1/devices
Zone state:      WebSocket request/reply →  wss://api.alula.net/ws/v1
Arm / disarm:    WebSocket write         →  wss://api.alula.net/ws/v1
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from typing import Any

import aiohttp

from .const import (
    ARM_LEVEL_AWAY,
    ARM_LEVEL_DISARM,
    ARM_LEVEL_NIGHT,
    ARM_LEVEL_STAY,
    ARM_VARIANTS,
    PROTEST_ANSWER_VARIANTS,
    BASE_URL,
    OAUTH_CLIENT_ID,
    OAUTH_CLIENT_SECRET,
    PATH_DEVICES_PANELS,
    PATH_TOKEN,
    REQUEST_TIMEOUT,
    TOKEN_REFRESH_BUFFER,
    WS_CHANNEL,
    WS_CONNECT_TIMEOUT,
    WS_RESPONSE_TIMEOUT,
    WS_URL,
    ZONE_BATCH_SIZE,
)

PATH_SELF = "/rest/v1/self"
from .models import AlarmPanel, PanelStatus, Zone, ZoneType

_LOGGER = logging.getLogger(__name__)

# Pause between zoneBypass writes, then once more before the arm command, so the
# panel can apply each bypass before arming starts.
BYPASS_WRITE_INTERVAL = 0.25
BYPASS_BEFORE_ARM_DELAY = 1.0
# After a proven forceArm, wait before the follow-up armingLevel write that
# carries armSilent and noEntryDelay. Short enough to still be inside the
# exit window on a Concord 4.
FORCEARM_THEN_LEVEL_DELAY = 1.0
# arminglevel_then_*: wait this long after the armingLevel write, so the panel
# is in its arming protest (keypad BYPASS / CANCEL prompt), before answering.
PROTEST_ANSWER_DELAY = 3.0
# Longest wait for the panel's ACK/NAK to the armingLevel write before the
# protest is answered anyway. A Concord 4 NAK arrives about 3.5 s after.
PROTEST_REPLY_TIMEOUT = 6.0
# Pause after the reply so the keypad BYPASS prompt is up before bypassing.
PROTEST_SETTLE_DELAY = 1.0
# After the reader dies or a write hits a closing transport, wait this long
# before the first reconnect, then double up to the cap. A brief network drop
# recovers on its own; a down cloud is not hammered.
WS_RECONNECT_MIN = 2.0
WS_RECONNECT_MAX = 60.0

# Life-safety zones are never auto-bypassed by force arm. An explicit
# set_zone_bypass() call can still target them.
_NO_AUTO_BYPASS: frozenset[ZoneType] = frozenset({ZoneType.SMOKE, ZoneType.CO})
# Raw Alula device type / zone type words that mean fire or life safety.
# A zone whose raw config mentions one of these is never auto-bypassed.
_LIFE_SAFETY_WORDS: tuple[str, ...] = (
    "SMOKE", "CO", "CARBON", "GAS", "HEAT", "FIRE", "FREEZE", "TEMP",
    "WATER", "FLOOD", "LEAK", "MOISTURE", "PANIC", "MEDICAL", "EMERG",
    "SAFETY", "24H", "24HR",
)

_SECRET_LOG_KEYS = frozenset({
    "pin",
    "password",
    "access_token",
    "refresh_token",
    "client_secret",
    "authorization",
    "keypadkeycodes",
    "userpin",
    "duresspin",
})
# Named helix objects whose whole body is a code list (sendMfd payloads).
_SECRET_PAYLOAD_NAMES = frozenset({"userpin", "duresspin"})
_REDACTED = "***"
# Query values and bearer tokens that must never reach a log line.
_SECRET_QUERY = re.compile(
    r"(?i)(access_token|refresh_token|client_secret|password|pin)=([^&\s\"']+)"
)
_SECRET_BEARER = re.compile(r"(?i)(bearer\s+)\S+")


def _is_secret_key(key: Any, item: Any) -> bool:
    lowered = str(key).lower()
    if lowered in _SECRET_LOG_KEYS:
        return True
    # Any list-valued *pin* / *code* field is treated as a code (e.g. digit arrays).
    return isinstance(item, list) and ("pin" in lowered or "code" in lowered)


def safe_error_text(exc: BaseException) -> str:
    """Exception text safe to log. Never includes a PIN, password, or token."""
    text = _SECRET_QUERY.sub(r"\1=***", str(exc))
    return _SECRET_BEARER.sub(r"\1***", text)


def _redact(value: Any) -> Any:
    """Return a copy safe to log. Never log a PIN, password, or token."""
    if isinstance(value, dict):
        name = value.get("name")
        secret_body = isinstance(name, str) and (
            name.lower() in _SECRET_PAYLOAD_NAMES or "pin" in name.lower()
        )
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if _is_secret_key(key, item):
                redacted[key] = _REDACTED
            elif secret_body and key in ("items", "value"):
                redacted[key] = _REDACTED
            else:
                redacted[key] = _redact(item)
        return redacted
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _is_life_safety_raw(zone: Zone) -> bool:
    """True if the zone's raw Alula config names a fire/life-safety type."""
    raw = getattr(zone, "raw", None) or {}
    words: list[str] = []
    for key in ("deviceType", "zoneType", "type", "zoneFunction", "group"):
        value = raw.get(key) if isinstance(raw, dict) else None
        if isinstance(value, str):
            words.append(value.upper())
    for word in words:
        for token in _LIFE_SAFETY_WORDS:
            if word == token or word.startswith(token + "_") or token in word.split("_"):
                return True
            if len(token) > 3 and token in word:
                return True
    return False


def _parse_device_type(device_type: str) -> ZoneType:
    """Map Alula deviceType strings (e.g. 'DWS') to ZoneType enum."""
    t = device_type.upper()
    if t in ("DWS", "DOOR", "WINDOW"):
        return ZoneType.DOOR
    if t in ("PIR", "MOTION", "MD"):
        return ZoneType.MOTION
    if t in ("SMOKE", "SMOKE_DET"):
        return ZoneType.SMOKE
    if t in ("CO", "CO_DET"):
        return ZoneType.CO
    if t in ("GLASS", "GB", "GLASS_BREAK"):
        return ZoneType.GLASS_BREAK
    return ZoneType.OTHER


# Map public arm mode strings → byte codes the WebSocket expects
_ARM_MODE_MAP: dict[str, int] = {
    "disarm": ARM_LEVEL_DISARM,
    "stay": ARM_LEVEL_STAY,
    "home": ARM_LEVEL_STAY,
    "night": ARM_LEVEL_NIGHT,
    "away": ARM_LEVEL_AWAY,
}

# String names used by partitionArmingLevelChange (ConnectFlex).
_PARTITION_LEVEL_NAME: dict[int, str] = {
    ARM_LEVEL_DISARM: "disarm",
    ARM_LEVEL_STAY: "stay",
    ARM_LEVEL_NIGHT: "night",
    ARM_LEVEL_AWAY: "away",
}


def _panel_reply(msg: dict) -> tuple[str | None, str | None, str]:
    """Pull request id, cmdrsp, and NAK reasons out of a panel frame."""
    if not isinstance(msg, dict):
        return None, None, ""
    nodes: list[dict] = [msg]
    event = msg.get("event")
    if isinstance(event, dict):
        data = event.get("data")
        if isinstance(data, dict):
            nodes.append(data)
            payload = data.get("payload")
            if isinstance(payload, dict):
                nodes.append(payload)
    send = msg.get("send")
    if isinstance(send, dict):
        nodes.append(send)
        payload = send.get("payload")
        if isinstance(payload, dict):
            nodes.append(payload)
    request_id: str | None = None
    cmdrsp: str | None = None
    reasons: list[str] = []
    for node in nodes:
        if request_id is None:
            raw_id = node.get("requestId", node.get("requestID"))
            if raw_id:
                request_id = str(raw_id)
        raw_cmd = node.get("cmdrsp")
        if cmdrsp is None and isinstance(raw_cmd, str):
            cmdrsp = raw_cmd.lower()
        nak = node.get("nakReasons")
        if isinstance(nak, list):
            for item in nak:
                if isinstance(item, dict):
                    reason = item.get("reason", item.get("message"))
                    if reason:
                        reasons.append(str(reason))
                elif item:
                    reasons.append(str(item))
    return request_id, cmdrsp, ", ".join(reasons)


def _socket_usable(ws: object) -> bool:
    """True when a send on this socket can succeed.

    aiohttp leaves ``ClientWebSocketResponse.closed`` False while the
    transport is closing. ``WebSocketWriter`` then raises
    ``ClientConnectionResetError`` ("Cannot write to closing transport").
    When that happens from the reader's automatic pong, the exception leaves
    ``receive()`` before ``closed`` is set, so a ``.closed`` check keeps
    reusing the dead socket.
    """
    if ws is None:
        return False
    try:
        if ws.closed:  # type: ignore[attr-defined]
            return False
    except Exception:
        return False
    if getattr(ws, "_closing", False):
        return False
    writer = getattr(ws, "_writer", None)
    if writer is not None and getattr(writer, "_closing", False):
        return False
    transport = getattr(writer, "transport", None) if writer is not None else None
    is_closing = getattr(transport, "is_closing", None)
    if callable(is_closing):
        try:
            if is_closing():
                return False
        except Exception:
            return False
    return True


def _abort_ws(ws: object) -> None:
    """Release a socket aiohttp may still report as open. Never awaits."""
    if ws is None:
        return
    set_closed = getattr(ws, "_set_closed", None)
    if callable(set_closed):
        try:
            set_closed()
        except Exception:
            _LOGGER.debug("Alula WebSocket mark-closed failed", exc_info=True)
    response = getattr(ws, "_response", None)
    if response is not None:
        closer = getattr(response, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                _LOGGER.debug("Alula WebSocket response close failed", exc_info=True)
    writer = getattr(ws, "_writer", None)
    transport = getattr(writer, "transport", None) if writer is not None else None
    if writer is not None:
        try:
            writer._closing = True
        except Exception:
            pass
    if transport is not None:
        try:
            is_closing = getattr(transport, "is_closing", None)
            if not callable(is_closing) or not is_closing():
                transport.close()
        except Exception:
            _LOGGER.debug("Alula WebSocket transport close failed", exc_info=True)
    try:
        if getattr(ws, "closed", False) is False:
            ws.closed = True  # type: ignore[attr-defined]
    except Exception:
        pass


class AlulaAuthError(Exception):
    """Invalid credentials or expired token."""


class AlulaApiError(Exception):
    """Unexpected API / network error."""


class AlulaClient:
    """Async client for the Alula alarm panel API.

    Usage::

        async with AlulaClient() as client:
            await client.login("user@example.com", "password")
            panel = await client.get_panel_status()
            print(panel.arm_state)
            await client.arm("away")
            await client.disarm()
    """

    def __init__(self, base_url: str = BASE_URL, ws_url: str = WS_URL) -> None:
        self._base_url = base_url.rstrip("/")
        self._ws_url = ws_url
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._ws_task: asyncio.Task | None = None
        self._ws_ready: asyncio.Event = asyncio.Event()
        self._ws_lock = asyncio.Lock()
        self._reconnect_task: asyncio.Task | None = None
        self._shutting_down = False
        self._ws_backoff = WS_RECONNECT_MIN
        self._ws_retry_after = 0.0

        # Token state
        self._access_token: str | None = None
        self._refresh_token: str | None = None
        self._token_expires_at: float = 0.0
        self._user_id: str | None = None   # API user ID, needed for write commands

        # Latest zone data received from WebSocket
        self._zones: dict[str, Zone] = {}  # keyed by zone index string (0-based)
        self._zone_configs: dict[str, dict] = {}  # zone config data keyed by index

        # Previous keypad armed flag for transition detection
        self._prev_keypad_armed: bool | None = None

        # Panel metadata from panelDefinition (populated during init)
        self._max_zones: int = 64
        self._highest_zone_index: int | None = None  # from highestUsedIndexes

        # Panel id cache (filled after first get_panel_status)
        self._panel_id: str | None = None

        # Optional callback fired when keypad indicates an arm state transition
        self.on_arm_state_change: callable | None = None
        # Optional callback fired after a dropped socket is connected again.
        self.on_ws_connect: callable | None = None

        # Latest helix panelStatus (exit/entry delay); see PanelStatus.
        self._panel_status: PanelStatus | None = None
        # Optional callback fired when a new panelStatus version arrives.
        self.on_panel_status: callable | None = None

        # Request ids of arm commands waiting for a panel ack or NAK.
        # Each entry is the envelope id plus the inner requestId.
        self._arm_inflight: list[set[str]] = []
        # Set when the panel answers an arm command; holds (cmdrsp, reasons).
        self._arm_reply_event: asyncio.Event | None = None
        self._arm_reply: tuple[str, str] | None = None
        # Request ids of disarm commands; their ACK/NAK fires on_disarm_reply.
        self._disarm_ids: set[str] = set()
        # Optional callback(cmdrsp, reasons) for a disarm ACK ("ack") or NAK ("nak").
        self.on_disarm_reply: callable | None = None

    @property
    def ws_connected(self) -> bool:
        """Whether a write on the current WebSocket can succeed.

        ``ClientWebSocketResponse.closed`` stays False while the transport is
        closing. The receive task finishing, or the transport reporting
        ``is_closing()``, means the socket is dead and must be replaced.
        """
        if not _socket_usable(self._ws):
            return False
        task = self._ws_task
        return task is None or not task.done()

    # ------------------------------------------------------------------
    # Context manager
    # ------------------------------------------------------------------

    async def __aenter__(self) -> AlulaClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def close(self) -> None:
        self._shutting_down = True
        self.on_ws_connect = None
        await self._cancel_task(self._reconnect_task)
        self._reconnect_task = None
        ws = self._ws
        task = self._ws_task
        self._ws = None
        self._ws_task = None
        await self._cancel_task(task)
        _abort_ws(ws)
        await self._reset_http_session()

    def drop_failed_socket(self) -> None:
        """Forget a socket that can no longer be written.

        Safe when nothing is open. A failed poll must call this so the next
        poll opens a new socket instead of writing to a closing transport.
        """
        self._drop_ws(self._ws)

    async def recover_after_failure(self) -> None:
        """Drop a dead socket and HTTP session so a later poll can reconnect."""
        self.drop_failed_socket()
        await self._reset_http_session()

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def login(self, username: str, password: str) -> None:
        """Authenticate with username/password and store the token."""
        data = await self._token_request({
            "grant_type": "password",
            "username": username,
            "password": password,
            "client_id": OAUTH_CLIENT_ID,
            "client_secret": OAUTH_CLIENT_SECRET,
        })
        self._store_token(data)
        _LOGGER.debug("Alula login OK, token expires in %ds", data.get("expires_in", 0))
        # Fetch user ID needed for write commands
        self._user_id = await self._fetch_user_id()

    async def _refresh_access_token(self) -> None:
        if not self._refresh_token:
            raise AlulaAuthError("No refresh token available — call login() first")
        _LOGGER.debug("Refreshing Alula access token")
        data = await self._token_request({
            "grant_type": "refresh_token",
            "refresh_token": self._refresh_token,
            "client_id": OAUTH_CLIENT_ID,
            "client_secret": OAUTH_CLIENT_SECRET,
        })
        self._store_token(data)

    def _store_token(self, data: dict) -> None:
        self._access_token = data["access_token"]
        expires_in: int = data.get("expires_in", 900)
        self._token_expires_at = time.monotonic() + expires_in
        self._refresh_token = data.get("refresh_token", self._refresh_token)

    async def _maybe_refresh_token(self) -> None:
        remaining = self._token_expires_at - time.monotonic()
        if remaining > TOKEN_REFRESH_BUFFER:
            return
        await self._refresh_access_token()

    async def _fetch_user_id(self) -> str | None:
        try:
            data = await self._get(self._base_url + PATH_SELF)
            uid = data.get("data", {}).get("id")
            _LOGGER.debug("Alula user ID: %s", uid)
            return uid
        except Exception as exc:
            _LOGGER.warning("Could not fetch user ID: %s", exc)
            return None

    async def _token_request(self, payload: dict) -> dict:
        url = self._base_url + PATH_TOKEN
        try:
            async with self._get_session().post(
                url,
                data=payload,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT),
            ) as resp:
                if resp.status == 400:
                    body = await resp.json()
                    raise AlulaAuthError(
                        f"Auth failed: {body.get('error_description', body)}"
                    )
                if not resp.ok:
                    raise AlulaApiError(f"Token endpoint returned {resp.status}")
                return await resp.json()
        except asyncio.CancelledError:
            raise
        except (AlulaAuthError, AlulaApiError):
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            await self._reset_http_session()
            self.drop_failed_socket()
            raise AlulaApiError(
                f"Alula request failed: {safe_error_text(err)}"
            ) from err

    # ------------------------------------------------------------------
    # REST: panel status
    # ------------------------------------------------------------------

    async def get_panel_status(self, panel_id: str | None = None) -> AlarmPanel:
        """Return current panel arm state via REST polling.

        Also refreshes zone list from the last WebSocket data if available.
        """
        await self._maybe_refresh_token()
        url = self._base_url + PATH_DEVICES_PANELS
        data = await self._get(url)
        items = data.get("data", [])
        if not items:
            raise AlulaApiError("No panels found on this account")

        # If caller specified a panel_id, find it; otherwise use the first
        panel_data = next(
            (d for d in items if str(d.get("id")) == panel_id),
            items[0],
        )
        self._panel_id = str(panel_data["id"])
        zones = list(self._zones.values())
        panel = AlarmPanel.from_api(panel_data, zones=zones)
        panel.rest_fetched_at = time.time()
        panel.apply_status(self._panel_status, time.time())
        return panel

    @property
    def panel_status(self) -> PanelStatus | None:
        """Last panelStatus seen on device.helix (None until one arrives)."""
        return self._panel_status

    async def request_panel_status(self, device_id: str | None = None) -> None:
        """Ask the panel for ``panelStatus``; the reply arrives as sendMfd."""
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")
        await self._ensure_ws()
        await self._ws_send({
            "channel": WS_CHANNEL,
            "id": str(uuid.uuid4()),
            "send": {
                "cmdrsp": "requestMfd",
                "deviceId": dev_id,
                "payload": [{"name": "panelStatus"}],
                "requestId": str(uuid.uuid4()),
            },
        })

    # ------------------------------------------------------------------
    # WebSocket: connect + receive loop
    # ------------------------------------------------------------------

    async def connect_ws(self, *, ignore_backoff: bool = False) -> None:
        """Open the WebSocket, wait for ready, then subscribe to device channels.

        A closing or half-dead socket is replaced. Background polls pass
        ``ignore_backoff=False`` so a down cloud is retried with backoff.
        Arm, disarm, and bypass pass through ``_ensure_ws``, which reconnects
        immediately.
        """
        if self.ws_connected:
            return
        # A closing transport stays referenced with .closed False. Drop it
        # before any backoff wait so nothing writes to it.
        if self._ws is not None:
            self._drop_ws(self._ws)
        if not ignore_backoff and time.monotonic() < self._ws_retry_after:
            return
        await self._maybe_refresh_token()
        was_retry = False
        async with self._ws_lock:
            if self.ws_connected:
                return
            if not ignore_backoff and time.monotonic() < self._ws_retry_after:
                return
            was_retry = await self._connect_ws_locked()
        # Definition wait is outside the lock so an arm/disarm/bypass that
        # arrives now can send on the new socket, as it could before.
        try:
            await asyncio.sleep(WS_RESPONSE_TIMEOUT)
        except asyncio.CancelledError:
            self._drop_ws(self._ws)
            raise
        if not self.ws_connected:
            self._drop_ws(self._ws)
            raise AlulaApiError("WebSocket closed while connecting")
        self._reset_backoff()
        if was_retry:
            _LOGGER.info("Alula WebSocket reconnected")
        else:
            _LOGGER.debug("Alula WebSocket connected and subscribed")
        if was_retry and self.on_ws_connect is not None:
            try:
                self.on_ws_connect()
            except Exception as exc:  # never let a callback kill the reconnect
                _LOGGER.debug("on_ws_connect callback failed: %s", safe_error_text(exc))

    async def _connect_ws_locked(self) -> bool:
        """Open and subscribe. Caller holds ``_ws_lock``.

        True when this call is recovering a dropped socket.
        """
        if not self._panel_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")
        was_retry = (
            self._ws_backoff != WS_RECONNECT_MIN or self._ws_retry_after > 0.0
        )
        await self._discard_current_socket()

        # Token stays in the URL only. Log the endpoint, never the query.
        ws_url = f"{self._ws_url}?access_token={self._access_token}"
        _LOGGER.debug("Connecting Alula WebSocket: %s", self._ws_url)
        ready = asyncio.Event()
        self._ws_ready = ready
        ws: aiohttp.ClientWebSocketResponse | None = None
        try:
            ws = await self._get_session().ws_connect(
                ws_url,
                timeout=aiohttp.ClientWSTimeout(ws_close=WS_CONNECT_TIMEOUT),
            )
            self._ws = ws
            self._ws_task = asyncio.create_task(
                self._ws_receive_loop(ws), name="alula-ws-recv"
            )
            self._silence_task(self._ws_task)

            # Wait for the server's "ready" message before subscribing
            await asyncio.wait_for(ready.wait(), timeout=WS_CONNECT_TIMEOUT)
            await self._subscribe_channels(self._panel_id)
        except asyncio.CancelledError:
            self._fail_connect(ws)
            raise
        except Exception:
            self._fail_connect(ws)
            raise
        return was_retry

    def _fail_connect(self, ws: object) -> None:
        """Drop a half-open socket and make sure a retry is scheduled."""
        target = ws if ws is not None else self._ws
        if target is not None:
            self._drop_ws(target)
        if self._shutting_down or self.ws_connected:
            return
        self._arm_backoff()
        self._schedule_reconnect()

    async def _subscribe_channels(self, panel_id: str) -> None:
        """Subscribe and request the panel definition. Same payloads as before."""
        for channel in ("device.status", "device.helix", "device.keypad"):
            await self._ws_send({
                "channel": channel,
                "id": str(uuid.uuid4()),
                "subscribe": {"deviceId": panel_id},
            })

        # Enable virtual keypad push stream (triggers virtualKeypadOutput events)
        await self._ws_send({
            "channel": WS_CHANNEL,
            "id": str(uuid.uuid4()),
            "send": {
                "cmdrsp": "virtualKeypadInput",
                "deviceId": panel_id,
                "payload": {"enable": True},
                "requestId": str(uuid.uuid4()),
            },
        })

        # Request panel definition and highest used indexes so we know zone count
        await self._ws_send({
            "channel": WS_CHANNEL,
            "id": str(uuid.uuid4()),
            "send": {
                "cmdrsp": "requestMfd",
                "deviceId": panel_id,
                "payload": [
                    {"name": "panelDefinition"},
                    {"name": "highestUsedIndexes"},
                    {"name": "panelStatus"},
                ],
                "requestId": str(uuid.uuid4()),
            },
        })

    async def _ws_receive_loop(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Background task: read WebSocket messages and dispatch them.

        Any exit (server close, a closing transport, timeout) drops this
        socket. Leaving it in place is what made later polls reuse a
        transport aiohttp still reported as open.
        """
        try:
            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    await self._handle_ws_message(msg.json())
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    detail = ws.exception() if hasattr(ws, "exception") else msg.data
                    _LOGGER.warning(
                        "Alula WebSocket error: %s",
                        safe_error_text(detail) if isinstance(detail, BaseException)
                        else detail,
                    )
                    break
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _LOGGER.warning(
                "Alula WebSocket receive loop died: %s", safe_error_text(exc)
            )
        finally:
            _LOGGER.debug("Alula WebSocket receive loop exited")
            self._drop_ws(ws)

    async def _handle_ws_message(self, msg: dict) -> None:
        """Dispatch an incoming WebSocket message."""
        _LOGGER.debug("WS <<<: %s", _redact(msg))
        self._log_arm_reply(msg)

        # "ready" message — signal that subscriptions can now be sent
        if msg.get("message") == "ready" and "sessionId" in msg:
            _LOGGER.debug("WS ready, sessionId=%s", msg.get("sessionId"))
            self._ws_ready.set()
            return

        # All other messages: ingest zone/arm state data
        self._ingest_zone_data(msg)

    def _ingest_zone_data(self, msg: dict) -> None:
        """Extract and cache zone/arm state from any WS message.

        Messages from the server arrive as:
          {"channel":"device.helix","id":"...","event":{"data":{"cmdrsp":"sendMfd","payload":[...]},...}}
        or for push events:
          {"channel":"device.helix","id":"...","event":{"data":{"cmdrsp":"virtualKeypadOutput","payload":{...}},...}}
        """
        # Unwrap event envelope
        event = msg.get("event", {})
        data = event.get("data", {})
        cmdrsp = data.get("cmdrsp", "")

        # sendMfd: response to requestMfd — payload is a list of named objects
        if cmdrsp == "sendMfd":
            for item in data.get("payload", []):
                self._ingest_named_payload(item)
            return

        # virtualKeypadOutput: pushed arm/display state from the panel
        if cmdrsp == "virtualKeypadOutput":
            kp = data.get("payload", {})
            if isinstance(kp, dict):
                self._update_arm_state_from_keypad(kp)
            return

        # Fallback: some servers push zone events at the top level (older firmware)
        self._ingest_named_payload(msg.get("payload", {}))

    def _ingest_named_payload(self, item: dict) -> None:
        """Parse a single payload entry from a sendMfd response.

        Entries use the items[] format:
          {"name": "zoneStatus", "indexFirst": 0, "indexLast": N,
           "items": [{"index": 0, "value": {...}}, ...]}
        """
        if not isinstance(item, dict):
            return
        name = item.get("name", "")

        if name == "zoneConfiguration":
            for entry in item.get("items", []):
                idx = str(entry.get("index", "?"))
                cfg = entry.get("value", {})
                if not cfg:
                    continue
                self._zone_configs[idx] = cfg
                # Propagate name/type to existing zone object
                if idx in self._zones:
                    self._zones[idx].name = cfg.get("zoneName", self._zones[idx].name)
                    self._zones[idx].zone_type = _parse_device_type(cfg.get("deviceType", ""))

        elif name == "zoneStatus":
            for entry in item.get("items", []):
                idx = str(entry.get("index", "?"))
                value = entry.get("value", {})
                if not value:
                    continue
                cfg = self._zone_configs.get(idx, {})
                if idx not in self._zones:
                    zone_name = cfg.get("zoneName") or f"Zone {int(idx) + 1:02d}"
                    self._zones[idx] = Zone(
                        id=idx,
                        name=zone_name,
                        zone_type=_parse_device_type(cfg.get("deviceType", "")),
                        is_open=False,
                    )
                self._zones[idx].is_open = bool(value.get("open", False))
                self._zones[idx].is_bypassed = bool(value.get("bypassed", False))
                self._zones[idx].raw = value

        elif name == "panelDefinition":
            value = item.get("value", {})
            max_zones = value.get("maxZones")
            if max_zones:
                self._max_zones = int(max_zones)
                _LOGGER.debug("Panel maxZones=%d", self._max_zones)

        elif name == "highestUsedIndexes":
            value = item.get("value", {})
            # May be under "value" key directly or as a named field
            zone_idx = value.get("zoneIndex", value.get("zone"))
            if zone_idx is not None:
                self._highest_zone_index = int(zone_idx)
                _LOGGER.debug("Highest used zone index=%d", self._highest_zone_index)

        elif name == "panelStatus":
            self._ingest_panel_status(item)

        elif name in ("zoneUpdate", "zoneFault", "zoneRestore"):
            # Single-zone push (legacy flat format)
            value = item.get("value", item)
            try:
                zone = Zone.from_ws(value if isinstance(value, dict) else item)
                self._zones[zone.id] = zone
            except Exception:
                pass

    def _ingest_panel_status(self, item: dict, now: float | None = None) -> None:
        """Cache a panelStatus object and notify on a new statusVersion.

        A requestMfd reply re-sends the cached object; when its statusVersion
        matches the one we hold, keep the original start time so a running
        countdown is not reset.
        """
        status = PanelStatus.from_payload(item, time.time() if now is None else now)
        if status is None:
            return
        prev = self._panel_status
        same = (
            prev is not None
            and status.status_version is not None
            and status.status_version == prev.status_version
        )
        if same:
            status.received_at = prev.received_at
            status.started_at = min(prev.started_at, status.started_at)
        self._panel_status = status
        _LOGGER.debug(
            "panelStatus v%s: exit=%s entry=%s timer=%s level=%s",
            status.status_version, status.in_exit_delay, status.in_entry_delay,
            status.delay_timer, status.arming_level,
        )
        if not same and self.on_panel_status:
            try:
                self.on_panel_status()
            except Exception as exc:  # never let a callback kill the WS loop
                _LOGGER.debug("on_panel_status callback failed: %s", exc)

    def _update_arm_state_from_keypad(self, kp: dict) -> None:
        """Detect arm-state transitions from virtualKeypadOutput and request a REST refresh.

        The keypad push is NOT used as authoritative state — REST ``armingLevel``
        is the sole source of truth.  We only watch for transitions (armed flag
        changing, or triggered indicators) and fire the callback so the HA
        coordinator triggers an immediate REST poll.
        """
        _LOGGER.debug("virtualKeypadOutput payload: %s", _redact(kp))
        armed = kp.get("armed", False)
        fire = kp.get("fire", False)
        alarm_memory = kp.get("alarmMemory", False)
        triggered = fire or alarm_memory

        # Detect transitions only — fire callback so coordinator does a REST poll
        prev = self._prev_keypad_armed
        self._prev_keypad_armed = armed

        if prev is not None and (armed != prev or triggered):
            _LOGGER.debug(
                "Keypad transition detected (armed: %s → %s, triggered: %s), requesting refresh",
                prev, armed, triggered,
            )
            if self.on_arm_state_change:
                self.on_arm_state_change()

    # ------------------------------------------------------------------
    # WebSocket: zone status request
    # ------------------------------------------------------------------

    async def fetch_zone_statuses(self, device_id: str | None = None) -> list[Zone]:
        """Request zone statuses over WebSocket and return the result.

        Requests zoneConfiguration+zoneStatus in batches of 3 (matching the
        web app's behaviour) so the panel firmware doesn't drop large responses.
        """
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")

        await self._ensure_ws()

        # Determine range to request
        max_index = self._highest_zone_index if self._highest_zone_index is not None \
            else self._max_zones - 1

        # Send batched requests (3 zones per batch, matching the web app)
        for first in range(0, max_index + 1, ZONE_BATCH_SIZE):
            last = min(first + ZONE_BATCH_SIZE - 1, max_index)
            inner = {
                "deviceId": dev_id,
                "cmdrsp": "requestMfd",
                "payload": [
                    {"name": "zoneConfiguration", "indexFirst": first, "indexLast": last},
                    {"name": "zoneStatus", "indexFirst": first, "indexLast": last},
                ],
                "requestId": str(uuid.uuid4()),
            }
            await self._ws_send({"channel": WS_CHANNEL, "id": str(uuid.uuid4()), "send": inner})

        # Wait for panel responses (arrive as pushed sendMfd events)
        await asyncio.sleep(WS_RESPONSE_TIMEOUT)

        return list(self._zones.values())

    # ------------------------------------------------------------------
    # WebSocket: arm / disarm
    # ------------------------------------------------------------------

    async def arm(self, mode: str, user_number: int = 0,
                  silent: bool = False, no_entry_delay: bool = False,
                  device_id: str | None = None) -> None:
        """Arm the panel.

        :param mode: 'away', 'home'/'stay', or 'night'
        :param user_number: helix user index (0 = master)
        :param silent: arm without sounding exit beeps
        :param no_entry_delay: bypass entry delay
        """
        level = self._arm_level(mode)
        await self._send_arming_level(
            level, user_number, silent, no_entry_delay, device_id
        )

    async def disarm(self, pin: str | list[str],
                     silent: bool = False, no_entry_delay: bool = False,
                     device_id: str | None = None) -> None:
        """Disarm the panel.

        :param pin: user PIN code as a string ('1234') or list of digit strings (['1','2','3','4'])
        """
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")

        await self._ensure_ws()

        pin_digits = list(pin) if isinstance(pin, str) else [str(d) for d in pin]

        inner = {
            "deviceId": dev_id,
            "cmdrsp": "changeArmingLevelUsingCode",
            "payload": {
                "armingLevelValue": ARM_LEVEL_DISARM,
                "armSilent": silent,
                "noEntryDelay": no_entry_delay,
                "pin": pin_digits,
            },
            "requestId": str(uuid.uuid4()),
        }
        msg = {"channel": WS_CHANNEL, "id": str(uuid.uuid4()), "send": inner}
        # Before the send: the ACK can arrive while send_json yields.
        self._disarm_ids |= self._arm_ids(msg)
        if len(self._disarm_ids) > 40:
            self._disarm_ids = self._arm_ids(msg)
        # Traced so the panel ACK/NAK is logged at INFO. _redact masks the PIN.
        try:
            await self._ws_send(msg, arm_trace=True)
        except Exception:
            self._disarm_ids -= self._arm_ids(msg)
            raise
        _LOGGER.debug("Sent changeArmingLevelUsingCode (disarm) to panel %s", dev_id)

    async def _send_arming_level(
        self,
        level: int,
        user_number: int,
        silent: bool,
        no_entry_delay: bool,
        device_id: str | None,
    ) -> None:
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")

        await self._ensure_ws()

        inner = {
            "deviceId": dev_id,
            "cmdrsp": "writeMfd",
            "payload": [{
                "name": "armingLevel",
                "value": {
                    "armingLevelValue": level,
                    "userNumber": user_number,
                    "armSilent": silent,
                    "noEntryDelay": no_entry_delay,
                },
            }],
            "requestId": self._user_id or str(uuid.uuid4()),
        }
        msg = {"channel": WS_CHANNEL, "id": str(uuid.uuid4()), "send": inner}
        await self._ws_send(msg, arm_trace=True)

    async def force_arm(
        self,
        mode: str,
        user_number: int = 0,
        device_id: str | None = None,
        *,
        silent: bool = False,
        no_entry_delay: bool = False,
    ) -> None:
        """Arm with the panel's native ``forceArm`` write. No PIN is sent.

        On a Concord 4 with BAT-Connect this is the command that arms when
        zones are open. Bypassing zones and then sending ``armingLevel`` does
        not: the keypad stays on the indirect-bypass prompt.

        Payload, confirmed against cove-alula 1.4.0 ``async_force_arm``::

            [{"name": "forceArm",
              "value": {"armingLevelValue": N, "userNumber": 0}}]

        Levels match this client's existing map: 2 home/stay, 3 night, 4 away.

        ``armSilent`` and ``noEntryDelay`` are added only when one of them is
        true. No captured command shows those keys on ``forceArm``; that
        shape is unverified on a Concord 4. A default call keeps the payload
        that armed a Concord 4.
        """
        await self._send_force_arm(
            mode,
            user_number=user_number,
            device_id=device_id,
            silent=silent,
            no_entry_delay=no_entry_delay,
            include_flags=bool(silent or no_entry_delay),
        )

    async def arm_with_variant(
        self,
        mode: str,
        variant: str,
        user_number: int = 0,
        device_id: str | None = None,
        *,
        silent: bool = False,
        no_entry_delay: bool = False,
        exclude_indexes: set[int] | frozenset[int] | None = None,
    ) -> None:
        """Send one no-PIN arm shape so the payload can be live-tested.

        ``forcearm`` puts the flags on the forceArm value.
        ``arminglevel`` is the existing armingLevel write.
        ``partition`` is partitionArmingLevelChange with authType user.
        ``forcearm_then_arminglevel`` sends the proven forceArm, waits, then
        writes armingLevel with the flags.

        None of these send or store a PIN. The flags are unverified on a
        Concord 4. Concord 4 has no night level: pass mode ``home`` (stay)
        for the silent no-delay stay experiment.
        """
        kind = variant.strip().lower()
        if kind not in ARM_VARIANTS:
            raise ValueError(
                f"Invalid arm variant {variant!r}. Use: {', '.join(ARM_VARIANTS)}"
            )
        if kind == "forcearm":
            await self._send_force_arm(
                mode,
                user_number=user_number,
                device_id=device_id,
                silent=silent,
                no_entry_delay=no_entry_delay,
                include_flags=True,
            )
            return
        if kind == "arminglevel":
            await self.arm(
                mode,
                user_number=user_number,
                silent=silent,
                no_entry_delay=no_entry_delay,
                device_id=device_id,
            )
            return
        if kind in PROTEST_ANSWER_VARIANTS:
            await self._arm_and_answer_protest(
                mode,
                PROTEST_ANSWER_VARIANTS[kind],
                user_number=user_number,
                device_id=device_id,
                silent=silent,
                no_entry_delay=no_entry_delay,
                exclude_indexes=exclude_indexes,
            )
            return
        if kind == "partition":
            await self._send_partition_arm(
                mode,
                user_number=user_number,
                device_id=device_id,
                silent=silent,
                no_entry_delay=no_entry_delay,
            )
            return
        await self._send_force_arm(
            mode,
            user_number=user_number,
            device_id=device_id,
            silent=False,
            no_entry_delay=False,
            include_flags=False,
        )
        await asyncio.sleep(FORCEARM_THEN_LEVEL_DELAY)
        await self.arm(
            mode,
            user_number=user_number,
            silent=silent,
            no_entry_delay=no_entry_delay,
            device_id=device_id,
        )

    async def _arm_and_answer_protest(
        self,
        mode: str,
        answer: str,
        user_number: int = 0,
        device_id: str | None = None,
        *,
        silent: bool = False,
        no_entry_delay: bool = False,
        exclude_indexes: set[int] | frozenset[int] | None = None,
    ) -> list[int]:
        """Arm with armingLevel, then answer the panel's open-zone protest.

        On a Concord 4 with BAT-Connect, an arm with open zones is NAKed
        ("Protest Open Zones") and the keypad shows BYPASS / CANCEL. The
        panel ignores a zoneBypass sent while disarmed, but takes one sent
        while that prompt is up (live test 2026-11-21: armed Stay 8-15 s
        later with nobody at the keypad).

        Flow: refresh zone state, send armingLevel with the flags, wait for
        the panel ACK/NAK (at most ``PROTEST_REPLY_TIMEOUT``, at least
        ``PROTEST_ANSWER_DELAY``), then answer for every zone that is open
        right now:

        * ``zonebypass``: zoneBypass for each open zone (proven answer).
        * ``forcearm``: forceArm at the same level (did not arm in testing).
        * ``rearm``: the same armingLevel write again (did not arm).

        Fire and life-safety zones are never bypassed, nor any index in
        ``exclude_indexes``. No PIN is sent. Returns the indexes answered.
        """
        self._arm_level(mode)  # validate before anything is sent
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")
        excluded = {int(i) for i in (exclude_indexes or ())}

        try:
            await self.fetch_zone_statuses(device_id=dev_id)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - best effort refresh
            _LOGGER.warning(
                "Zone refresh before arm failed (%s); using the last known zone state",
                err,
            )

        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        self._arm_reply_event = event
        self._arm_reply = None
        started = loop.time()
        try:
            await self.arm(
                mode,
                user_number=user_number,
                silent=silent,
                no_entry_delay=no_entry_delay,
                device_id=dev_id,
            )
            try:
                await asyncio.wait_for(event.wait(), PROTEST_REPLY_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.info(
                    "No panel ACK/NAK for %s arm within %.0f s; answering anyway",
                    mode,
                    PROTEST_REPLY_TIMEOUT,
                )
        finally:
            if self._arm_reply_event is event:
                self._arm_reply_event = None
        reply = self._arm_reply
        if reply is not None:
            _LOGGER.info(
                "Panel replied %s to %s arm%s",
                reply[0].upper(),
                mode,
                f" ({reply[1]})" if reply[1] else "",
            )
        remaining = PROTEST_ANSWER_DELAY - (loop.time() - started)
        await asyncio.sleep(max(remaining, 0) + (PROTEST_SETTLE_DELAY if reply else 0))

        # Fresh state: the cache is updated by panel pushes while we waited.
        indexes = [
            i for i in self.open_bypassable_zone_indexes() if i not in excluded
        ]
        if excluded:
            _LOGGER.info("Never auto-bypassing zone index(es) %s", sorted(excluded))
        if not indexes:
            _LOGGER.info("No open bypassable zones; not answering a protest for %s", mode)
            return []
        _LOGGER.info(
            "Answering arming protest for open zone(s) %s with %s", indexes, answer
        )
        if answer == "forcearm":
            await self._send_force_arm(
                mode,
                user_number=user_number,
                device_id=dev_id,
                silent=False,
                no_entry_delay=False,
                include_flags=False,
            )
        elif answer == "rearm":
            await self.arm(
                mode,
                user_number=user_number,
                silent=silent,
                no_entry_delay=no_entry_delay,
                device_id=dev_id,
            )
        elif answer == "zonebypass":
            for offset, index in enumerate(indexes):
                if offset:
                    await asyncio.sleep(BYPASS_WRITE_INTERVAL)
                await self.set_zone_bypass(
                    index, True, user_number=user_number, device_id=dev_id
                )
        else:
            raise ValueError(f"Unknown protest answer {answer!r}")
        return indexes

    async def _send_force_arm(
        self,
        mode: str,
        user_number: int,
        device_id: str | None,
        silent: bool,
        no_entry_delay: bool,
        include_flags: bool,
    ) -> None:
        level = self._arm_level(mode)
        value: dict[str, Any] = {
            "armingLevelValue": level,
            "userNumber": int(user_number),
        }
        if include_flags:
            value["armSilent"] = bool(silent)
            value["noEntryDelay"] = bool(no_entry_delay)
        await self._send_write_mfd(
            [{"name": "forceArm", "value": value}],
            device_id,
            arm_trace=True,
        )

    async def _send_partition_arm(
        self,
        mode: str,
        user_number: int,
        device_id: str | None,
        silent: bool,
        no_entry_delay: bool,
    ) -> None:
        """partitionArmingLevelChange, authType user, no PIN.

        Payload matches the ConnectFlex arm in cove-alula
        ``_build_arming_command`` (kind ``partition``), including
        ``forceArm: false`` inside that payload. Unverified on a Concord 4.
        """
        level = self._arm_level(mode)
        name = _PARTITION_LEVEL_NAME.get(level)
        if name is None:
            raise ValueError(f"Partition arming does not support level {level}")
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")
        await self._ensure_ws()
        inner = {
            "deviceId": dev_id,
            "cmdrsp": "partitionArmingLevelChange",
            "payload": {
                "armingLevel": name,
                "partitions": [True, False, False, False, False, False, False, False],
                "armSilent": bool(silent),
                "noEntryDelay": bool(no_entry_delay),
                "authType": "user",
                "userNumber": int(user_number),
                "forceArm": False,
            },
            "requestId": str(uuid.uuid4()),
        }
        msg = {"channel": WS_CHANNEL, "id": str(uuid.uuid4()), "send": inner}
        await self._ws_send(msg, arm_trace=True)

    async def set_zone_bypass(
        self,
        zone_index: int,
        bypass: bool = True,
        user_number: int = 0,
        device_id: str | None = None,
    ) -> None:
        """Bypass or restore one zone. No PIN is sent.

        Payload, confirmed against cove-alula 1.4.0 ``async_set_zone_bypass``::

            {"name": "zoneBypass"|"zoneUnbypass",
             "indexFirst": i, "indexLast": i,
             "items": [{"index": i, "value": {"userNumber": 0}}]}

        ``zone_index`` is the 0-based Alula MFD index.
        """
        if isinstance(zone_index, bool) or not isinstance(zone_index, int):
            raise TypeError(f"zone_index must be an int, got {zone_index!r}")
        if zone_index < 0:
            raise ValueError(f"zone_index must be >= 0, got {zone_index}")
        name = "zoneBypass" if bypass else "zoneUnbypass"
        await self._send_write_mfd(
            [{
                "name": name,
                "indexFirst": zone_index,
                "indexLast": zone_index,
                "items": [{
                    "index": zone_index,
                    "value": {"userNumber": int(user_number)},
                }],
            }],
            device_id,
            arm_trace=True,
        )
        _LOGGER.debug("Sent %s for zone %d", name, zone_index)

    async def arm_bypassing_open(
        self,
        mode: str,
        user_number: int = 0,
        device_id: str | None = None,
        *,
        refresh_zones: bool = True,
        silent: bool = False,
        no_entry_delay: bool = False,
    ) -> list[int]:
        """Bypass currently open zones, then arm with the existing no-PIN arm.

        On a Concord 4 with BAT-Connect this does not bypass the zones. The
        panel stays disarmed and the keypad stays on the indirect-bypass
        prompt. Use ``force_arm`` instead.

        Smoke and CO zones are left alone. Every other open zone is sent
        ``zoneBypass``, including zones the cloud already marks bypassed,
        because a Concord keypad can still be waiting on its bypass prompt
        after the cloud has flipped that flag. Returns the indexes written.
        """
        self._arm_level(mode)  # validate before any bypass is sent
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")

        if refresh_zones:
            try:
                await self.fetch_zone_statuses(device_id=dev_id)
            except asyncio.CancelledError:
                raise
            except Exception as err:
                _LOGGER.warning(
                    "Zone refresh before force arm failed (%s); using the last known zone state",
                    err,
                )

        indexes = self.open_bypassable_zone_indexes()
        for offset, index in enumerate(indexes):
            if offset:
                await asyncio.sleep(BYPASS_WRITE_INTERVAL)
            await self.set_zone_bypass(
                index, True, user_number=user_number, device_id=dev_id
            )
        if indexes:
            _LOGGER.info(
                "Bypassed open zone(s) %s before arming %s",
                indexes,
                mode,
            )
            await asyncio.sleep(BYPASS_BEFORE_ARM_DELAY)
        else:
            _LOGGER.info("No open zones to bypass before arming %s", mode)
        await self.arm(
            mode,
            user_number=user_number,
            silent=silent,
            no_entry_delay=no_entry_delay,
            device_id=dev_id,
        )
        return indexes

    def open_bypassable_zone_indexes(self) -> list[int]:
        """0-based indexes of open zones that force arm may bypass."""
        found: list[int] = []
        for zone in self._zones.values():
            if not zone.is_open:
                continue
            if zone.zone_type in _NO_AUTO_BYPASS or _is_life_safety_raw(zone):
                _LOGGER.warning(
                    "Not auto-bypassing %s zone %s (%s)",
                    zone.zone_type.value,
                    zone.id,
                    zone.name,
                )
                continue
            try:
                found.append(int(zone.id))
            except (TypeError, ValueError):
                _LOGGER.warning("Skipping zone with non-numeric id %r", zone.id)
        return sorted(set(found))

    def _arm_level(self, mode: str) -> int:
        level = _ARM_MODE_MAP.get(mode.lower())
        if level is None:
            raise ValueError(
                f"Invalid arm mode {mode!r}. Use: away, stay/home, night"
            )
        return level

    async def _send_write_mfd(
        self,
        payload: list[dict],
        device_id: str | None,
        *,
        arm_trace: bool = False,
    ) -> None:
        """Send a writeMfd command on the device.helix channel."""
        dev_id = device_id or self._panel_id
        if not dev_id:
            raise AlulaApiError("Panel ID unknown — call get_panel_status() first")
        await self._ensure_ws()
        inner = {
            "deviceId": dev_id,
            "cmdrsp": "writeMfd",
            "bypassCache": True,
            "payload": payload,
            "requestId": self._user_id or str(uuid.uuid4()),
        }
        msg = {"channel": WS_CHANNEL, "id": str(uuid.uuid4()), "send": inner}
        await self._ws_send(msg, arm_trace=arm_trace)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)
            )
        return self._session

    async def _reset_http_session(self) -> None:
        """Close the HTTP session so the next call opens a fresh connector."""
        session = self._session
        self._session = None
        if session is None or getattr(session, "closed", False):
            return
        try:
            await session.close()
        except Exception as exc:
            _LOGGER.debug("Alula HTTP session close failed: %s", safe_error_text(exc))

    async def _discard_current_socket(self) -> None:
        """Drop a leftover socket without scheduling a reconnect."""
        ws = self._ws
        task = self._ws_task
        self._ws = None
        self._ws_task = None
        if (
            task is not None
            and task is not asyncio.current_task()
            and not task.done()
        ):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        _abort_ws(ws)

    def _drop_ws(self, ws: object) -> None:
        """Close ``ws`` and forget it if it is still the current socket.

        Called from the receive loop and from a failed send. A closing
        transport must not stay referenced: aiohttp reports it as not closed,
        and every later write raises ``Cannot write to closing transport``.
        """
        if ws is None:
            return
        current = self._ws is ws
        if current:
            self._ws = None
            task = self._ws_task
            self._ws_task = None
            if (
                task is not None
                and task is not asyncio.current_task()
                and not task.done()
            ):
                task.cancel()
        _abort_ws(ws)
        if current and not self._shutting_down:
            self._arm_backoff()
            self._schedule_reconnect()

    def _arm_backoff(self) -> None:
        if self._shutting_down:
            return
        if time.monotonic() < self._ws_retry_after:
            return
        delay = self._ws_backoff
        self._ws_retry_after = time.monotonic() + delay
        self._ws_backoff = min(delay * 2, WS_RECONNECT_MAX)
        _LOGGER.info("Alula WebSocket disconnected; reconnecting in %.0f s", delay)

    def _reset_backoff(self) -> None:
        self._ws_backoff = WS_RECONNECT_MIN
        self._ws_retry_after = 0.0

    def _schedule_reconnect(self) -> None:
        if self._shutting_down:
            return
        task = self._reconnect_task
        if task is not None and not task.done():
            return
        self._reconnect_task = asyncio.create_task(
            self._reconnect_loop(), name="alula-ws-reconnect"
        )
        self._silence_task(self._reconnect_task)

    async def _reconnect_loop(self) -> None:
        """Keep trying until the socket is usable or the client is closed."""
        while not self._shutting_down:
            delay = self._ws_retry_after - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if self._shutting_down or self.ws_connected:
                return
            try:
                await self.connect_ws(ignore_backoff=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _LOGGER.warning(
                    "Alula WebSocket reconnect failed: %s", safe_error_text(exc)
                )
                # connect_ws arms this too; a miss there must not tight-loop.
                self._arm_backoff()
                continue
            if self.ws_connected:
                return

    async def _cancel_task(self, task: asyncio.Task | None) -> None:
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    @staticmethod
    def _silence_task(task: asyncio.Task) -> None:
        def _done(finished: asyncio.Task) -> None:
            if finished.cancelled():
                return
            exc = finished.exception()
            if exc is not None:
                _LOGGER.debug(
                    "Alula background task ended: %s", safe_error_text(exc)
                )

        task.add_done_callback(_done)

    def _auth_headers(self) -> dict[str, str]:
        if not self._access_token:
            raise AlulaAuthError("Not authenticated — call login() first")
        return {"Authorization": f"Bearer {self._access_token}"}

    async def _get(self, url: str) -> Any:
        headers = {**self._auth_headers(), "Accept": "application/json"}
        try:
            async with self._get_session().get(url, headers=headers) as resp:
                return await self._handle_response(resp)
        except asyncio.CancelledError:
            raise
        except (AlulaAuthError, AlulaApiError):
            raise
        except (aiohttp.ClientError, TimeoutError, OSError) as err:
            await self._reset_http_session()
            self.drop_failed_socket()
            raise AlulaApiError(
                f"Alula request failed: {safe_error_text(err)}"
            ) from err

    async def _ensure_ws(self) -> None:
        """Connect WebSocket if not already open.

        Commands (arm, disarm, bypass) use this and reconnect immediately,
        ignoring the background poll's backoff.
        """
        await self._maybe_refresh_token()
        if not self.ws_connected:
            await self.connect_ws(ignore_backoff=True)

    def _arm_ids(self, msg: dict) -> set[str]:
        ids: set[str] = set()
        envelope_id = msg.get("id")
        if envelope_id:
            ids.add(str(envelope_id))
        send = msg.get("send")
        if isinstance(send, dict) and send.get("requestId"):
            ids.add(str(send["requestId"]))
        return ids

    def _note_arm_command(self, msg: dict) -> None:
        ids = self._arm_ids(msg)
        if not ids:
            return
        self._arm_inflight.append(ids)
        if len(self._arm_inflight) > 20:
            del self._arm_inflight[:-20]

    def _drop_arm_command(self, msg: dict) -> None:
        ids = self._arm_ids(msg)
        for group in self._arm_inflight:
            if group & ids:
                self._arm_inflight.remove(group)
                return

    def _log_arm_reply(self, msg: dict) -> None:
        """Log a panel ack or NAK for an arm command at INFO. Never a PIN."""
        if not self._arm_inflight:
            return
        request_id, cmdrsp, reasons = _panel_reply(msg)
        if cmdrsp not in ("ack", "nak"):
            return
        matched: set[str] | None = None
        if request_id:
            for group in self._arm_inflight:
                if request_id in group:
                    self._arm_inflight.remove(group)
                    matched = group
                    break
            if matched is None:
                return
        else:
            matched = self._arm_inflight.pop(0)
        self._arm_reply = (cmdrsp, reasons)
        if self._arm_reply_event is not None:
            self._arm_reply_event.set()
        if matched & self._disarm_ids:
            self._disarm_ids -= matched
            if self.on_disarm_reply:
                try:
                    self.on_disarm_reply(cmdrsp, reasons)
                except Exception as exc:  # never let a callback kill the WS loop
                    _LOGGER.debug("on_disarm_reply callback failed: %s", exc)
        redacted = _redact(msg)
        if reasons:
            _LOGGER.info(
                "Alula panel %s requestId=%s reasons=%s: %s",
                cmdrsp.upper(),
                request_id or "",
                reasons,
                redacted,
            )
            return
        _LOGGER.info(
            "Alula panel %s requestId=%s: %s",
            cmdrsp.upper(),
            request_id or "",
            redacted,
        )

    async def _ws_send(self, msg: dict, *, arm_trace: bool = False) -> None:
        ws = self._ws
        task = self._ws_task
        usable = _socket_usable(ws) and (task is None or not task.done())
        if not usable:
            # A failed write must not leave this object for the next poll.
            if ws is not None:
                self._drop_ws(ws)
            raise AlulaApiError("WebSocket not connected")
        redacted = _redact(msg)
        if arm_trace:
            # Record the id and log before the await. The receive loop can run
            # while send_json yields, and the ack can arrive before we resume.
            self._note_arm_command(msg)
            _LOGGER.info("Alula WS command: %s", redacted)
        else:
            _LOGGER.debug("WS >>>: %s", redacted)
        try:
            await ws.send_json(msg)
        except asyncio.CancelledError:
            if arm_trace:
                self._drop_arm_command(msg)
            raise
        except Exception:
            if arm_trace:
                self._drop_arm_command(msg)
            self._drop_ws(ws)
            raise

    @staticmethod
    async def _handle_response(resp: aiohttp.ClientResponse) -> Any:
        if resp.status == 401:
            raise AlulaAuthError("Alula API returned 401 — token invalid or expired")
        if not resp.ok:
            text = await resp.text()
            raise AlulaApiError(f"Alula API {resp.status}: {text[:200]}")
        return await resp.json()
