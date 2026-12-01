"""The embed socket holds a per-visitor and per-agent concurrency slot.

``POST /embed/{id}/session`` is limited to 10 a minute per address and each
socket it leads to may run ``EMBED_SESSION_MAX_SECONDS`` on the owner's model
key, so without a cap on sockets open at once one address held about 150
15-minute conversations. These tests run the real endpoint.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar, Self

import pytest

from app.api import embed
from app.core.embed_session import DIRECT, mint_embed_session
from app.main import app
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_browser_socket_auth import env  # noqa: F401

PER_IP = 3  # the default EMBED_SESSIONS_PER_IP_PER_AGENT


class _Held:
    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Any:
        await self._gate.wait()
        raise StopAsyncIteration


class _Model:
    gate: ClassVar[asyncio.Event]
    fail: ClassVar[bool] = False

    def __init__(self, **_: Any) -> None:
        self.connection = _Held(type(self).gate)

    async def __aenter__(self) -> Self:
        if type(self).fail:
            message = "provider refused"
            raise RuntimeError(message)
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def send_audio(self, _: bytes) -> None:
        return None

    async def handle_function_call_event(self, _: Any) -> None:
        return None


@pytest.fixture
def model(monkeypatch: pytest.MonkeyPatch) -> Any:
    _Model.gate = asyncio.Event()
    _Model.fail = False
    monkeypatch.setattr(embed, "GPTRealtimeSession", _Model)
    yield _Model
    _Model.gate.set()


def _connect(env: dict[str, Any]) -> ASGIWebSocketClient:  # noqa: F811
    token = mint_embed_session(agent_id=str(env["agent"].id), site=DIRECT).token
    return ASGIWebSocketClient(
        app, f"/ws/public/embed/{env['agent'].public_id}", query_string=f"session={token}"
    )


async def _open_n(env: dict[str, Any], n: int, stack: Any) -> list[ASGIWebSocketClient]:  # noqa: F811
    sockets = []
    for _ in range(n):
        sockets.append(await stack.enter_async_context(_connect(env)))
    return sockets


@pytest.mark.asyncio
async def test_one_address_cannot_hold_more_than_the_per_visitor_cap(
    env: dict[str, Any],  # noqa: F811
    model: Any,
) -> None:
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        live = await _open_n(env, PER_IP, stack)
        assert all(s.accepted for s in live)

        extra = await stack.enter_async_context(_connect(env))
        assert not extra.accepted, "the cap+1th concurrent session from one address was accepted"
        assert extra.close_code == embed.EMBED_SESSION_BUSY


@pytest.mark.asyncio
async def test_a_slot_comes_back_when_a_socket_closes(
    env: dict[str, Any],  # noqa: F811
    model: Any,
) -> None:
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        live = await _open_n(env, PER_IP, stack)
        await live[0].disconnect()
        await asyncio.sleep(0.05)
        again = await stack.enter_async_context(_connect(env))
        assert again.accepted


@pytest.mark.asyncio
async def test_a_slot_comes_back_when_the_model_session_fails(
    env: dict[str, Any],  # noqa: F811
    model: Any,
) -> None:
    model.fail = True
    for _ in range(PER_IP + 2):
        async with _connect(env) as ws:
            await ws.drain()
    model.fail = False
    async with _connect(env) as ws:
        assert ws.accepted
        assert (await ws.receive_json() or {}).get("type") == "session.ready"


@pytest.mark.asyncio
async def test_a_slot_comes_back_when_the_session_expires(
    env: dict[str, Any],  # noqa: F811
    model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings
    from app.core.embed_session import EMBED_SESSION_EXPIRED

    monkeypatch.setattr(settings, "EMBED_SESSION_MAX_SECONDS", 3)
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        live = await _open_n(env, PER_IP, stack)
        for ws in live:
            await ws.drain(deadline_s=6.0)
            assert ws.close_code == EMBED_SESSION_EXPIRED
        again = await stack.enter_async_context(_connect(env))
        assert again.accepted


@pytest.mark.asyncio
async def test_other_addresses_are_not_blocked_by_one_full_address(
    env: dict[str, Any],  # noqa: F811
    model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import AsyncExitStack

    async with AsyncExitStack() as stack:
        await _open_n(env, PER_IP, stack)
        monkeypatch.setattr(embed, "_socket_client_ip", lambda _ws: "203.0.113.9")
        other = await stack.enter_async_context(_connect(env))
        assert other.accepted


@pytest.mark.asyncio
async def test_the_per_agent_cap_holds_across_addresses(
    env: dict[str, Any],  # noqa: F811
    model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import AsyncExitStack

    from app.core.config import settings

    monkeypatch.setattr(settings, "EMBED_SESSIONS_PER_AGENT", 2)
    addresses = iter(["203.0.113.1", "203.0.113.2", "203.0.113.3"])
    monkeypatch.setattr(embed, "_socket_client_ip", lambda _ws: next(addresses))
    async with AsyncExitStack() as stack:
        first = await stack.enter_async_context(_connect(env))
        second = await stack.enter_async_context(_connect(env))
        third = await stack.enter_async_context(_connect(env))
        assert first.accepted
        assert second.accepted
        assert not third.accepted
        assert third.close_code == embed.EMBED_SESSION_BUSY


@pytest.mark.asyncio
async def test_it_fails_closed_when_the_store_is_down(
    env: dict[str, Any],  # noqa: F811
    model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _down() -> Any:
        message = "redis down"
        raise ConnectionError(message)

    monkeypatch.setattr("app.core.embed_session_limit._store", _down)
    async with _connect(env) as ws:
        assert not ws.accepted
        assert ws.close_code == embed.EMBED_SESSION_BUSY
