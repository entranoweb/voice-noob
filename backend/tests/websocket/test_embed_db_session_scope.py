"""A live embedded widget conversation holds no database connection.

The embed socket kept its request-scoped session for the whole conversation, so
with ``pool_size + max_overflow`` visitors talking at once every other request
(and every further visitor) waited for a conversation to end. These tests run
the real endpoint against a pool of exactly one connection.
"""

from __future__ import annotations

import asyncio
from typing import Any, ClassVar, Self

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import embed
from app.core.embed_session import DIRECT, mint_embed_session
from app.main import app
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_browser_socket_auth import env  # noqa: F401
from tests.websocket.test_call_db_session_scope import (
    REQUEST_BUDGET_S,
    one_connection_pool,  # noqa: F401
)


class _HeldConnection:
    """A model connection that stays open until the test lets it end."""

    def __init__(self, gate: asyncio.Event) -> None:
        self._gate = gate

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Any:
        await self._gate.wait()
        raise StopAsyncIteration


class _EmbedFakeSession:
    """Stands in for the model session; records how it was given its database."""

    gate: ClassVar[asyncio.Event]
    kwargs: ClassVar[list[dict[str, Any]]] = []
    events: ClassVar[list[str]] = []

    def __init__(self, **kwargs: Any) -> None:
        type(self).events.append("model_open")
        type(self).kwargs.append(kwargs)
        self._db_scope = kwargs.get("db_scope")
        self.connection = _HeldConnection(type(self).gate)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def send_audio(self, _: bytes) -> None:
        return None

    async def handle_function_call_event(self, _: Any) -> None:
        return None


@pytest.fixture
def fake_model(monkeypatch: pytest.MonkeyPatch) -> Any:
    _EmbedFakeSession.gate = asyncio.Event()
    _EmbedFakeSession.kwargs = []
    _EmbedFakeSession.events = []
    monkeypatch.setattr(embed, "GPTRealtimeSession", _EmbedFakeSession)
    yield _EmbedFakeSession
    _EmbedFakeSession.gate.set()


def _connect(env: dict[str, Any]) -> ASGIWebSocketClient:  # noqa: F811
    token = mint_embed_session(agent_id=str(env["agent"].id), site=DIRECT).token
    return ASGIWebSocketClient(
        app, f"/ws/public/embed/{env['agent'].public_id}", query_string=f"session={token}"
    )


@pytest.mark.asyncio
async def test_the_request_connection_is_released_before_the_model_session_opens(
    env: dict[str, Any],  # noqa: F811
    fake_model: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_close = AsyncSession.close

    async def _close(self: AsyncSession) -> None:
        fake_model.events.append("db_close")
        await real_close(self)

    monkeypatch.setattr(AsyncSession, "close", _close)
    async with _connect(env) as ws:
        assert (await ws.receive_json() or {}).get("type") == "session.ready"

    assert "db_close" in fake_model.events
    assert fake_model.events.index("db_close") < fake_model.events.index("model_open")


@pytest.mark.asyncio
async def test_the_model_session_is_given_a_scope_and_no_session(
    env: dict[str, Any],  # noqa: F811
    fake_model: Any,
) -> None:
    async with _connect(env) as ws:
        assert (await ws.receive_json() or {}).get("type") == "session.ready"

    assert fake_model.kwargs[0]["db"] is None
    assert callable(fake_model.kwargs[0]["db_scope"])


@pytest.mark.asyncio
async def test_two_conversations_proceed_on_a_pool_of_one(
    env: dict[str, Any],  # noqa: F811
    one_connection_pool: async_sessionmaker[AsyncSession],  # noqa: F811
    fake_model: Any,
) -> None:
    """The first conversation is live and holds nothing, so the second is admitted."""
    async with _connect(env) as first:
        assert (await first.receive_json() or {}).get("type") == "session.ready"

        async with _connect(env) as second:
            ready = await asyncio.wait_for(second.receive_json(), timeout=REQUEST_BUDGET_S)
            assert (ready or {}).get("type") == "session.ready"

            # A tool call's fresh short session also gets the connection.
            scope = fake_model.kwargs[0]["db_scope"]

            async def _tool_call() -> int:
                async with scope() as db:
                    return int((await db.execute(text("select 1"))).scalar_one())

            assert await asyncio.wait_for(_tool_call(), timeout=REQUEST_BUDGET_S) == 1

    assert len(fake_model.kwargs) == 2
