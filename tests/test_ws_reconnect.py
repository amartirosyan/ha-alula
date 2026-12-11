"""WebSocket and HTTP recovery after a dropped connection. No panel, no PIN.

aiohttp reports a closing transport as not closed and raises
``ClientConnectionResetError: Cannot write to closing transport`` from the
reader (automatic pong) and from the next send. These tests use that
contract: ``closed`` stays False until the client drops the socket itself.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import aiohttp
import pytest
from test_optimistic_disarm import _coordinator, _load_coordinator, _panel

from pyalula.client import (
    AlulaApiError,
    AlulaAuthError,
    AlulaClient,
    safe_error_text,
)
from pyalula.models import ArmState, Zone, ZoneType

TOKEN = "sekret-token"
_READY = {"message": "ready", "sessionId": "sess-1"}


class _Msg:
    def __init__(self, data: dict) -> None:
        self.type = aiohttp.WSMsgType.TEXT
        self._data = data

    def json(self) -> dict:
        return self._data


class _Socket:
    """Stand-in for aiohttp's client WebSocket."""

    def __init__(
        self,
        messages: list | None = None,
        *,
        closing: bool = False,
        fail_send: bool = False,
    ) -> None:
        self.closed = False
        self.sent: list[dict] = []
        self.sends = 0
        self.fail_send = fail_send
        self._queue = list(messages or [])
        self._done = asyncio.Event()
        self._writer = SimpleNamespace(
            _closing=False,
            transport=SimpleNamespace(is_closing=lambda: closing, close=lambda: None),
        )

    def __aiter__(self) -> _Socket:
        return self

    async def __anext__(self) -> _Msg:
        if self._queue:
            return self._queue.pop(0)
        await self._done.wait()
        raise StopAsyncIteration

    async def send_json(self, msg: dict) -> None:
        self.sends += 1
        if self.fail_send or self._writer.transport.is_closing():
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )
        self.sent.append(msg)

    def exception(self) -> BaseException | None:
        return None


class _DyingSocket(_Socket):
    """Reader dies the way aiohttp's pong does, without marking closed."""

    def __init__(self, message: str) -> None:
        super().__init__()
        self._message = message

    async def __anext__(self) -> _Msg:
        raise aiohttp.ClientConnectionResetError(self._message)


class _Session:
    def __init__(self, connect) -> None:
        self.closed = False
        self.connect = connect
        self.closes = 0

    async def ws_connect(self, url: str, timeout: object) -> _Socket:
        return await self.connect(url, timeout)

    def get(self, *args: object, **kwargs: object) -> object:
        raise AssertionError("unexpected HTTP GET")

    async def close(self) -> None:
        self.closed = True
        self.closes += 1


def _client(monkeypatch: pytest.MonkeyPatch, *, minimum: float = 30.0) -> AlulaClient:
    """Client that will not dial the real cloud if a reconnect slips out."""
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MIN", minimum)
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MAX", 60.0)
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    client._max_zones = 1
    client._highest_zone_index = 0

    async def _refuse(url: str, timeout: object) -> _Socket:
        raise aiohttp.ClientConnectionError("refusing outbound connect in test")

    client._session = _Session(_refuse)
    return client


async def _stop(client: AlulaClient) -> None:
    await client.close()


def _zone() -> Zone:
    return Zone(id="0", name="Front Door", zone_type=ZoneType.DOOR, is_open=True)


def _panel_with_zone() -> object:
    panel = _panel("disarm")
    panel.zones = [_zone()]
    return panel


# ---- pure helpers ----------------------------------------------------------

def test_safe_error_text_redacts_tokens() -> None:
    text = safe_error_text(
        aiohttp.ClientConnectionError(
            "wss://api.example/ws?access_token=sekret-token&x=1 Bearer sekret-token"
        )
    )
    assert "sekret-token" not in text
    assert "access_token=***" in text
    assert "Bearer ***" in text


# ---- client ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_closing_socket_is_not_writable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """closed stays False; the client must still refuse the socket."""
    client = _client(monkeypatch)
    dead = _Socket(closing=True)
    client._ws = dead
    assert dead.closed is False
    assert client.ws_connected is False
    try:
        with pytest.raises(AlulaApiError):
            await client._ws_send({"channel": "device.helix", "id": "1"})
        assert dead.sends == 0
        assert client._ws is None
        assert dead.closed is True
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_receive_loop_drops_socket_and_redacts_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(monkeypatch, minimum=30)
    dead = _DyingSocket(
        "Cannot write to closing transport access_token=sekret-token"
    )
    client._ws = dead
    assert dead.closed is False
    try:
        with caplog.at_level(logging.DEBUG):
            await client._ws_receive_loop(dead)
        assert client._ws is None
        assert client.ws_connected is False
        assert dead.closed is True
        assert "receive loop died" in caplog.text
        assert "sekret-token" not in caplog.text
        assert "access_token=***" in caplog.text
        # A retry was armed. It must not keep the dead socket.
        assert client._reconnect_task is not None
        assert not client._reconnect_task.done()
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_arm_reconnects_during_backoff_without_a_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arm does not wait out poll backoff, and the payload is unchanged."""
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._user_id = "user-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    client._ws_retry_after = time.monotonic() + 60
    client._ws_backoff = 60
    dead = _Socket(closing=True)
    client._ws = dead

    async def connect(url: str, timeout: object) -> _Socket:
        return _Socket([_Msg(_READY)])

    client._session = _Session(connect)
    client._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    try:
        await client.arm("away")
        assert client.ws_connected is True
        assert dead.sends == 0
        arm = [
            msg for msg in client._ws.sent
            if msg.get("send", {}).get("cmdrsp") == "writeMfd"
            and msg["send"]["payload"][0]["name"] == "armingLevel"
        ]
        assert len(arm) == 1
        value = arm[0]["send"]["payload"][0]["value"]
        assert value["armingLevelValue"] == 4
        assert "pin" not in value
        assert TOKEN not in str(arm)
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_failed_send_clears_socket_for_the_next_connect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The production failure: send raises, .closed is still False."""
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MIN", 0.02)
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MAX", 0.2)
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    client._max_zones = 1
    client._highest_zone_index = 0
    dead = _Socket(fail_send=True)
    client._ws = dead
    opened: list[_Socket] = []

    async def connect(url: str, timeout: object) -> _Socket:
        assert TOKEN in url  # the wire still authenticates
        sock = _Socket([_Msg(_READY)])
        opened.append(sock)
        return sock

    client._session = _Session(connect)
    # Stop the background loop from racing this test's own second connect.
    client._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    try:
        assert dead.closed is False
        assert client.ws_connected is True
        with pytest.raises(aiohttp.ClientConnectionResetError):
            await client._ws_send({"channel": "device.helix", "id": "1"})
        assert dead.sends == 1
        assert client._ws is None
        assert dead.closed is True

        # Backoff from that failure. Once it elapses, connect opens a new socket
        # and does not touch the dead one again.
        await asyncio.sleep(0.05)
        await client.connect_ws()
        assert client.ws_connected is True
        assert client._ws is opened[-1]
        assert dead.sends == 1
        assert any(msg.get("subscribe") for msg in opened[-1].sent)
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_reconnect_backoff_grows_and_then_resets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MIN", 0.02)
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MAX", 0.5)
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    failures = {"n": 0}

    async def connect(url: str, timeout: object) -> _Socket:
        failures["n"] += 1
        if failures["n"] < 3:
            raise aiohttp.ClientConnectionError(f"down {url}")
        return _Socket([_Msg(_READY)])

    client._session = _Session(connect)
    # The loop is tested separately. Here each failure is one call, with the
    # previous wait treated as already elapsed so the delay can double.
    client._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    try:
        for expected in (0.04, 0.08):
            with pytest.raises(aiohttp.ClientConnectionError):
                await client.connect_ws(ignore_backoff=True)
            assert client._ws_backoff == expected
            assert client._ws is None
            client._ws_retry_after = 0.0
        await client.connect_ws(ignore_backoff=True)
        assert client.ws_connected is True
        assert client._ws_backoff == 0.02
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_background_loop_reconnects_after_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MIN", 0.02)
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MAX", 0.2)
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    attempts = {"n": 0}

    async def connect(url: str, timeout: object) -> _Socket:
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise aiohttp.ClientConnectionError("still down")
        return _Socket([_Msg(_READY)])

    client._session = _Session(connect)
    try:
        client._arm_backoff()
        client._schedule_reconnect()
        for _ in range(40):
            if client.ws_connected:
                break
            await asyncio.sleep(0.02)
        assert client.ws_connected is True
        assert attempts["n"] >= 2
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_http_drop_replaces_session_and_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    dead = _Socket(closing=True)
    client._ws = dead

    class _Ctx:
        async def __aenter__(self) -> None:
            raise aiohttp.ClientConnectionResetError(
                "Cannot write to closing transport"
            )

        async def __aexit__(self, *args: object) -> bool:
            return False

    class _Boom:
        def __init__(self) -> None:
            self.closed = False

        def get(self, *args: object, **kwargs: object) -> _Ctx:
            return _Ctx()

        async def close(self) -> None:
            self.closed = True

    boom = _Boom()
    client._session = boom  # type: ignore[assignment]
    try:
        with pytest.raises(AlulaApiError, match="Alula request failed"):
            await client.get_panel_status()
        assert client._session is None
        assert client._ws is None
        assert dead.closed is True
        assert boom.closed is True
        nxt = client._get_session()
        assert nxt is not boom
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_http_401_keeps_session_and_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    healthy = _Socket()
    client._ws = healthy

    class _Resp:
        status = 401
        ok = False

        async def __aenter__(self) -> _Resp:
            return self

        async def __aexit__(self, *args: object) -> bool:
            return False

    class _Sess:
        def __init__(self) -> None:
            self.closed = False
            self.closes = 0

        def get(self, *args: object, **kwargs: object) -> _Resp:
            return _Resp()

        async def close(self) -> None:
            self.closed = True
            self.closes += 1

    sess = _Sess()
    client._session = sess  # type: ignore[assignment]
    try:
        with pytest.raises(AlulaAuthError):
            await client.get_panel_status()
        assert client._session is sess
        assert sess.closes == 0
        assert client._ws is healthy
        assert healthy.closed is False
    finally:
        await _stop(client)


# ---- coordinator -----------------------------------------------------------

def _update_failed() -> type[Exception]:
    _load_coordinator()
    import homeassistant.helpers.update_coordinator as uc

    return uc.UpdateFailed


@pytest.mark.asyncio
async def test_poll_keeps_rest_state_and_reconnects(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The Dec 10 failure: every poll wrote the closing socket and gave up."""
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MIN", 0.05)
    monkeypatch.setattr("pyalula.client.WS_RECONNECT_MAX", 0.5)
    monkeypatch.setattr("pyalula.client.WS_RESPONSE_TIMEOUT", 0)
    monkeypatch.setattr("pyalula.client.WS_CONNECT_TIMEOUT", 1)
    client = AlulaClient()
    client._panel_id = "panel-1"
    client._access_token = TOKEN
    client._token_expires_at = time.monotonic() + 3600
    client._max_zones = 1
    client._highest_zone_index = 0
    client._zones["0"] = _zone()
    dead = _Socket(closing=True)
    client._ws = dead
    connects: list[_Socket] = []
    attempts = {"n": 0}

    async def connect_counting(url: str, timeout: object) -> _Socket:
        attempts["n"] += 1
        sock = _Socket([_Msg(_READY)])
        connects.append(sock)
        return sock

    client._session = _Session(connect_counting)
    # Drive the second poll ourselves so the background loop cannot race it.
    client._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    client.get_panel_status = _async_panel  # type: ignore[method-assign]
    coord = _coordinator(client)
    try:
        with caplog.at_level(logging.DEBUG):
            first = await coord._async_update_data()
        assert first.arm_state == ArmState.DISARMED
        assert [z.id for z in first.zones] == ["0"]
        assert dead.sends == 0
        assert attempts["n"] == 0
        assert client._ws is None
        assert dead.closed is True
        assert TOKEN not in caplog.text

        await asyncio.sleep(0.12)
        second = await coord._async_update_data()
        assert second.arm_state == ArmState.DISARMED
        assert [z.id for z in second.zones] == ["0"]
        assert client.ws_connected is True
        assert client._ws is not dead
        assert dead.sends == 0
        assert attempts["n"] == 1
        assert any(msg.get("subscribe") for msg in connects[-1].sent)
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_failed_handshake_keeps_rest_and_hides_token(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(monkeypatch, minimum=30)

    async def connect(url: str, timeout: object) -> _Socket:
        raise aiohttp.ClientConnectionError(f"dial failed {url}")

    client._session = _Session(connect)
    client._schedule_reconnect = lambda: None  # type: ignore[method-assign]
    client.get_panel_status = _async_panel  # type: ignore[method-assign]
    coord = _coordinator(client)
    try:
        with caplog.at_level(logging.DEBUG):
            panel = await coord._async_update_data()
        assert panel.arm_state == ArmState.DISARMED
        assert client.ws_connected is False
        assert TOKEN not in caplog.text
        assert "access_token=***" in caplog.text
        assert "REST state kept" in caplog.text
    finally:
        await _stop(client)


async def _async_panel(panel_id: str | None = None) -> object:
    return _panel_with_zone()


@pytest.mark.asyncio
async def test_auth_failure_still_fails_the_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)

    async def _nope(panel_id: str | None = None) -> object:
        raise AlulaAuthError("nope")

    client.get_panel_status = _nope  # type: ignore[method-assign]
    coord = _coordinator(client)
    try:
        with pytest.raises(_update_failed()):
            await coord._async_update_data()
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_unexpected_poll_error_drops_the_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)
    dead = _Socket(closing=True)
    client._ws = dead

    async def _boom(panel_id: str | None = None) -> object:
        raise RuntimeError("Cannot write to closing transport")

    client.get_panel_status = _boom  # type: ignore[method-assign]
    coord = _coordinator(client)
    try:
        with pytest.raises(_update_failed()):
            await coord._async_update_data()
        assert client._ws is None
        assert dead.closed is True
    finally:
        await _stop(client)


@pytest.mark.asyncio
async def test_delay_refresh_keeps_rest_when_websocket_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _client(monkeypatch)

    async def _status_fails() -> None:
        raise aiohttp.ClientConnectionResetError(
            "Cannot write to closing transport"
        )

    async def _rest(panel_id: str | None = None) -> object:
        return _panel("away")

    client.request_panel_status = _status_fails  # type: ignore[method-assign]
    client.get_panel_status = _rest  # type: ignore[method-assign]
    coord = _coordinator(client)
    coord.data = _panel("stay")
    try:
        await coord._async_delay_refresh()
        assert coord.data.arm_state == ArmState.ARMED_AWAY
    finally:
        await _stop(client)
