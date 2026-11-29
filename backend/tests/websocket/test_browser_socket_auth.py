"""The browser-facing sockets and the embed endpoints admit only who they should.

Two surfaces, two kinds of caller.

The dashboard socket is for a signed-in user talking to their own agent. It used
to accept anyone who knew an agent id and a workspace id, and open a model
session on the owner's key with the agent's tools.

The embed surface is public by design, so it cannot ask who you are. It asks
instead for a session that an origin-checked endpoint minted, and it bounds what
a session can do. Its tool endpoint used to run any enabled tool for anyone who
sent the agent's public id.

Every refusal here is asserted together with "no model session was opened",
because that is the cost an attacker was able to impose.
"""

from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar, Self

import fakeredis
import jwt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import embed, realtime
from app.core import stream_token_use, ws_ticket
from app.core.config import settings
from app.core.embed_session import (
    DIRECT,
    EMBED_SESSION_REJECTED,
    mint_embed_session,
)
from app.core.limits import (
    MARKER_RESERVE,
    MAX_JSON_BODY_BYTES,
    TRANSCRIPT_MAX_CHARS,
    truncation_marker,
)
from app.db.session import get_db, get_db_scope
from app.main import app
from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.user import User
from app.models.workspace import AgentWorkspace, Workspace
from tests.websocket.asgi_ws import ASGIWebSocketClient

FRONTEND = "https://app.synthiq.example"
CUSTOMER = "https://shop.example.com"
STRANGER = "https://evil.example"


class _Event:
    type = "session.updated"


class _Connection:
    def __init__(self) -> None:
        self._events = [_Event()]

    def __aiter__(self) -> _Connection:
        return self

    async def __anext__(self) -> Any:
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


class _FakeRealtimeSession:
    """Stands in for the model session and records what it was opened with."""

    opened: ClassVar[int] = 0
    configs: ClassVar[list[dict[str, Any]]] = []
    # "model_open" here and "db_close" from a patched AsyncSession.close, in order.
    events: ClassVar[list[str]] = []

    def __init__(self, **kwargs: Any) -> None:
        type(self).opened += 1
        type(self).events.append("model_open")
        type(self).configs.append(kwargs.get("agent_config", {}))
        self.connection = _Connection()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def send_audio(self, _: bytes) -> None:
        return None

    async def handle_function_call_event(self, _: Any) -> None:
        return None


def _access_token(user_id: int, *, expires_in: int = 600) -> str:
    return jwt.encode(
        {"sub": str(user_id), "exp": datetime.now(UTC) + timedelta(seconds=expires_in)},
        settings.SECRET_KEY,
        algorithm=settings.ALGORITHM,
    )


@pytest_asyncio.fixture
async def env(test_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async with session_maker() as session:
        owner = User(
            email=f"owner-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",  # noqa: S106
            full_name="Owner",
            is_active=True,
        )
        other = User(
            email=f"other-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",  # noqa: S106
            full_name="Someone Else",
            is_active=True,
        )
        session.add_all([owner, other])
        await session.commit()
        await session.refresh(owner)
        await session.refresh(other)

        workspace = Workspace(id=uuid.uuid4(), user_id=owner.id, name="Main")
        agent = Agent(
            id=uuid.uuid4(),
            user_id=owner.id,
            name="Front Desk",
            system_prompt="You are a receptionist.",
            is_active=True,
            voice="shimmer",
            language="en",
            enabled_tools=["crm"],
            enable_transcript=True,
            pricing_tier="premium",
            public_id=f"ag_{uuid.uuid4().hex[:10]}",
            embed_enabled=True,
            allowed_domains=["shop.example.com"],
            embed_settings={},
        )
        session.add_all([workspace, agent])
        await session.commit()
        session.add(AgentWorkspace(id=uuid.uuid4(), agent_id=agent.id, workspace_id=workspace.id))
        await session.commit()
        await session.refresh(agent)

    monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND)
    monkeypatch.setattr(settings, "CORS_ORIGINS", [FRONTEND])
    monkeypatch.setattr(settings, "EMBED_ALLOW_ANY_ORIGIN_WHEN_UNSET", False)
    monkeypatch.setattr(settings, "EMBED_TOOLS_DEFAULT_ENABLED", False)
    monkeypatch.setattr(settings, "EMBED_SESSION_MAX_SECONDS", 900)
    monkeypatch.setattr(realtime, "GPTRealtimeSession", _FakeRealtimeSession)
    monkeypatch.setattr(embed, "GPTRealtimeSession", _FakeRealtimeSession)
    _FakeRealtimeSession.opened = 0
    _FakeRealtimeSession.configs = []
    store = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def _fake_store() -> Any:
        return store

    monkeypatch.setattr(ws_ticket, "_store", _fake_store)
    _FakeRealtimeSession.events = []

    async def override_get_db() -> Any:
        async with session_maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_db_scope] = lambda: session_maker
    try:
        yield {
            "owner": owner,
            "other": other,
            "agent": agent,
            "workspace": workspace,
            "sessions": session_maker,
            "store": store,
        }
    finally:
        app.dependency_overrides.clear()


def _dashboard_path(env: dict[str, Any]) -> str:
    return f"/ws/realtime/{env['agent'].id}"


def _dashboard_query(env: dict[str, Any], ticket: str | None, param: str = "ticket") -> str:
    query = f"workspace_id={env['workspace'].id}"
    return f"{query}&{param}={ticket}" if ticket else query


async def _ticket(env: dict[str, Any], user_id: int) -> str:
    return await ws_ticket.mint_ws_ticket(user_id, str(env["agent"].id))


class TestDashboardSocket:
    async def _refused(
        self, env: dict[str, Any], ticket: str | None, code: int, param: str = "ticket"
    ) -> None:
        async with ASGIWebSocketClient(
            app, _dashboard_path(env), query_string=_dashboard_query(env, ticket, param)
        ) as ws:
            assert not ws.accepted, "an unauthorised socket was accepted"
            assert ws.close_code == code
        assert _FakeRealtimeSession.opened == 0

    @pytest.mark.asyncio
    async def test_knowing_the_agent_and_workspace_ids_is_not_enough(
        self, env: dict[str, Any]
    ) -> None:
        """The hole as it stood: no credential at all."""
        await self._refused(env, None, realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    async def test_an_unknown_ticket_is_refused(self, env: dict[str, Any]) -> None:
        await self._refused(env, "wst_never-minted", realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("param", ["token", "ticket", "access_token"])
    async def test_an_access_token_is_not_accepted_in_the_url(
        self, env: dict[str, Any], param: str
    ) -> None:
        """The leak this closes: a valid dashboard JWT in the query string used to
        open the socket. Valid and unexpired, it must now be refused everywhere."""
        await self._refused(
            env, _access_token(env["owner"].id), realtime.REALTIME_SOCKET_UNAUTHENTICATED, param
        )

    @pytest.mark.asyncio
    async def test_a_ticket_works_once(self, env: dict[str, Any]) -> None:
        ticket = await _ticket(env, env["owner"].id)
        async with ASGIWebSocketClient(
            app, _dashboard_path(env), query_string=_dashboard_query(env, ticket)
        ) as ws:
            assert ws.accepted
        assert _FakeRealtimeSession.opened == 1
        _FakeRealtimeSession.opened = 0  # _refused asserts no new session was opened
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    async def test_a_ticket_only_opens_the_agent_it_was_issued_for(
        self, env: dict[str, Any]
    ) -> None:
        ticket = await ws_ticket.mint_ws_ticket(env["owner"].id, str(uuid.uuid4()))
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_UNAUTHENTICATED)
        # and the wrong-agent attempt spent it
        assert await ws_ticket.redeem_ws_ticket(ticket, "anything") is None

    @pytest.mark.asyncio
    async def test_a_refused_attempt_still_spends_the_ticket(self, env: dict[str, Any]) -> None:
        ticket = await _ticket(env, env["other"].id)
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_FORBIDDEN)
        assert await ws_ticket.redeem_ws_ticket(ticket, str(env["agent"].id)) is None

    @pytest.mark.asyncio
    async def test_a_ticket_lives_thirty_seconds_and_is_stored_hashed(
        self, env: dict[str, Any]
    ) -> None:
        ticket = await _ticket(env, env["owner"].id)
        keys = [k async for k in env["store"].scan_iter("*")]
        assert len(keys) == 1
        assert ticket not in keys[0]
        assert 0 < await env["store"].ttl(keys[0]) <= ws_ticket.TICKET_TTL_SECONDS == 30

    @pytest.mark.asyncio
    async def test_an_expired_ticket_is_refused(self, env: dict[str, Any]) -> None:
        ticket = await _ticket(env, env["owner"].id)
        await env["store"].flushall()  # what the TTL does at 30 s
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    async def test_a_disabled_account_cannot_use_a_ticket(self, env: dict[str, Any]) -> None:
        ticket = await _ticket(env, env["owner"].id)
        async with env["sessions"]() as session:
            owner = await session.get(User, env["owner"].id)
            assert owner is not None
            owner.is_active = False
            await session.commit()
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    async def test_with_the_store_down_nothing_is_admitted(
        self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ticket = await _ticket(env, env["owner"].id)

        async def _down() -> Any:
            raise ConnectionError("redis is down")

        monkeypatch.setattr(ws_ticket, "_store", _down)
        await self._refused(env, ticket, realtime.REALTIME_SOCKET_UNAUTHENTICATED)

    @pytest.mark.asyncio
    async def test_another_signed_in_user_cannot_reach_this_agent(
        self, env: dict[str, Any]
    ) -> None:
        await self._refused(
            env, await _ticket(env, env["other"].id), realtime.REALTIME_SOCKET_FORBIDDEN
        )

    @pytest.mark.asyncio
    async def test_the_owner_is_admitted(self, env: dict[str, Any]) -> None:
        """The control: the same request with the owner's login opens a session."""
        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=_dashboard_query(env, await _ticket(env, env["owner"].id)),
        ) as ws:
            assert ws.accepted
            ready = await ws.receive_json()
            assert ready is not None
            assert ready["type"] == "session.ready"
        assert _FakeRealtimeSession.opened == 1

    @pytest.mark.asyncio
    async def test_the_request_connection_is_released_before_the_model_session_opens(
        self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The conversation lasts minutes; the admission session must not span it."""
        real_close = AsyncSession.close

        async def _close(self: AsyncSession) -> None:
            _FakeRealtimeSession.events.append("db_close")
            await real_close(self)

        monkeypatch.setattr(AsyncSession, "close", _close)
        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=_dashboard_query(env, await _ticket(env, env["owner"].id)),
        ) as ws:
            assert (await ws.receive_json() or {}).get("type") == "session.ready"

        events = _FakeRealtimeSession.events
        assert "db_close" in events
        assert events.index("db_close") < events.index("model_open")

    @pytest.mark.asyncio
    async def test_the_session_is_told_the_agents_tier(self, env: dict[str, Any]) -> None:
        """Without the tier the session cannot pick the mini model for a mini agent."""
        async with env["sessions"]() as session:
            agent = await session.get(Agent, env["agent"].id)
            assert agent is not None
            agent.pricing_tier = "premium-mini"
            await session.commit()
        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=_dashboard_query(env, await _ticket(env, env["owner"].id)),
        ) as ws:
            assert ws.accepted
            await ws.receive_json()
        assert _FakeRealtimeSession.configs[0]["pricing_tier"] == "premium-mini"

    @pytest.mark.asyncio
    async def test_a_workspace_the_caller_does_not_own_is_refused(
        self, env: dict[str, Any]
    ) -> None:
        """A link row to somebody else's workspace is not a licence to use its key."""
        async with env["sessions"]() as session:
            foreign = Workspace(id=uuid.uuid4(), user_id=env["other"].id, name="Theirs")
            session.add(foreign)
            await session.commit()
            session.add(
                AgentWorkspace(id=uuid.uuid4(), agent_id=env["agent"].id, workspace_id=foreign.id)
            )
            await session.commit()

        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=f"workspace_id={foreign.id}&ticket={await _ticket(env, env['owner'].id)}",
        ) as ws:
            first = await ws.receive_json() if ws.accepted else None
            assert first is None or first["type"] == "error"
            assert ws.close_code == 4003 or first is not None
        assert _FakeRealtimeSession.opened == 0

    @pytest.mark.asyncio
    async def test_the_default_link_is_the_workspace_the_socket_runs_in(
        self, env: dict[str, Any]
    ) -> None:
        """Two links: only the default one is the agent's workspace, as for /token."""
        async with env["sessions"]() as session:
            second = Workspace(id=uuid.uuid4(), user_id=env["owner"].id, name="Second")
            session.add(second)
            await session.commit()
            session.add(
                AgentWorkspace(
                    id=uuid.uuid4(),
                    agent_id=env["agent"].id,
                    workspace_id=second.id,
                    is_default=True,
                )
            )
            await session.commit()

        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=_dashboard_query(env, await _ticket(env, env["owner"].id)),
        ) as ws:
            first = await ws.receive_json() if ws.accepted else None
            assert first is not None
            assert first["type"] == "error"
        assert _FakeRealtimeSession.opened == 0

        async with ASGIWebSocketClient(
            app,
            _dashboard_path(env),
            query_string=f"workspace_id={second.id}&ticket={await _ticket(env, env['owner'].id)}",
        ) as ws:
            assert ws.accepted
            ready = await ws.receive_json()
            assert ready is not None
            assert ready["type"] == "session.ready"
        assert _FakeRealtimeSession.opened == 1


class TestTicketEndpoint:
    @pytest.mark.asyncio
    async def test_it_needs_the_normal_login(self, env: dict[str, Any]) -> None:
        async with _client() as client:
            body = {"agent_id": str(env["agent"].id)}
            none = await client.post("/api/v1/realtime/ticket", json=body)
            bad = await client.post(
                "/api/v1/realtime/ticket", json=body, headers={"Authorization": "Bearer nonsense"}
            )
        assert none.status_code in (401, 403)
        assert bad.status_code == 401

    @pytest.mark.asyncio
    async def test_a_login_gets_a_ticket_that_opens_the_socket_once(
        self, env: dict[str, Any]
    ) -> None:
        jwt_value = _access_token(env["owner"].id)
        async with _client() as client:
            response = await client.post(
                "/api/v1/realtime/ticket",
                json={"agent_id": str(env["agent"].id)},
                headers={"Authorization": f"Bearer {jwt_value}"},
            )
        assert response.status_code == 200
        body = response.json()
        assert body["expires_in"] == 30
        assert body["ticket"] != jwt_value
        assert jwt_value not in response.text
        async with ASGIWebSocketClient(
            app, _dashboard_path(env), query_string=_dashboard_query(env, body["ticket"])
        ) as ws:
            assert ws.accepted
            ready = await ws.receive_json()
            assert ready is not None
            assert ready["type"] == "session.ready"
        assert _FakeRealtimeSession.opened == 1

    @pytest.mark.asyncio
    async def test_with_the_store_down_it_says_so_instead_of_returning_a_dead_ticket(
        self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _down() -> Any:
            raise ConnectionError("redis is down")

        monkeypatch.setattr(ws_ticket, "_store", _down)
        async with _client() as client:
            response = await client.post(
                "/api/v1/realtime/ticket",
                json={"agent_id": str(env["agent"].id)},
                headers={"Authorization": f"Bearer {_access_token(env['owner'].id)}"},
            )
        assert response.status_code == 503
        assert "ticket" not in response.json()


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://internal:8000")


class TestEmbedSessionMinting:
    @pytest.mark.asyncio
    async def test_an_allowed_site_gets_a_session(self, env: dict[str, Any]) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/session", headers={"Origin": CUSTOMER}
            )
        assert response.status_code == 200, response.text
        assert response.json()["session_id"]

    @pytest.mark.asyncio
    async def test_a_site_not_on_the_list_is_refused(self, env: dict[str, Any]) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/session", headers={"Origin": STRANGER}
            )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_our_own_iframe_is_judged_by_the_page_around_it(
        self, env: dict[str, Any]
    ) -> None:
        url = f"/api/public/embed/{env['agent'].public_id}/session"
        async with _client() as client:
            allowed = await client.post(
                url, headers={"Origin": FRONTEND, "X-Embed-Parent-Origin": CUSTOMER}
            )
            refused = await client.post(
                url, headers={"Origin": FRONTEND, "X-Embed-Parent-Origin": STRANGER}
            )
        assert allowed.status_code == 200, allowed.text
        assert refused.status_code == 403

    @pytest.mark.asyncio
    async def test_an_agent_with_no_allowed_domains_admits_no_other_site(
        self, env: dict[str, Any]
    ) -> None:
        """An empty list used to mean every site."""
        async with env["sessions"]() as session:
            agent = (
                await session.execute(select(Agent).where(Agent.id == env["agent"].id))
            ).scalar_one()
            agent.allowed_domains = []
            await session.commit()

        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/session", headers={"Origin": CUSTOMER}
            )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_minting_is_rate_limited_per_address(self, env: dict[str, Any]) -> None:
        url = f"/api/public/embed/{env['agent'].public_id}/session"
        async with _client() as client:
            statuses = [
                (await client.post(url, headers={"Origin": CUSTOMER})).status_code
                for _ in range(12)
            ]
        assert statuses[:10] == [200] * 10
        assert 429 in statuses[10:]


class TestEmbedToolCall:
    def _url(self, env: dict[str, Any]) -> str:
        return f"/api/public/embed/{env['agent'].public_id}/tool-call"

    def _session(self, env: dict[str, Any], site: str = "shop.example.com") -> str:
        return mint_embed_session(agent_id=str(env["agent"].id), site=site).token

    @pytest.mark.asyncio
    async def test_the_public_id_alone_runs_nothing(self, env: dict[str, Any]) -> None:
        """The hole as it stood: this request used to execute the tool."""
        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": CUSTOMER},
                json={"tool_name": "crm_search", "arguments": {}},
            )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_a_session_from_another_site_is_refused(self, env: dict[str, Any]) -> None:
        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": STRANGER, "X-Embed-Session": self._session(env)},
                json={"tool_name": "crm_search", "arguments": {}},
            )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_an_expired_session_is_refused(self, env: dict[str, Any]) -> None:
        stale = mint_embed_session(
            agent_id=str(env["agent"].id), site="shop.example.com", now=time.time() - 3600
        ).token
        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": CUSTOMER, "X-Embed-Session": stale},
                json={"tool_name": "crm_search", "arguments": {}},
            )
        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_a_valid_session_still_runs_no_tool_until_the_owner_allows_it(
        self, env: dict[str, Any]
    ) -> None:
        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": CUSTOMER, "X-Embed-Session": self._session(env)},
                json={"tool_name": "crm_search", "arguments": {}},
            )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_with_tools_allowed_the_request_reaches_the_tool_check(
        self, env: dict[str, Any]
    ) -> None:
        """Past both gates, a tool the agent does not have is declined by name
        rather than by status: the control that the gates are not simply shut."""
        async with env["sessions"]() as session:
            agent = (
                await session.execute(select(Agent).where(Agent.id == env["agent"].id))
            ).scalar_one()
            agent.embed_settings = {"allow_tools": True}
            await session.commit()

        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": CUSTOMER, "X-Embed-Session": self._session(env)},
                json={"tool_name": "definitely_not_a_tool", "arguments": {}},
            )
        assert response.status_code == 200, response.text
        assert response.json()["success"] is False

    @pytest.mark.asyncio
    async def test_a_tool_failure_does_not_hand_the_visitor_the_exception_text(
        self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The visitor is unauthenticated. A database error carries the SQL and
        the bound parameters of whoever the query was about."""
        from sqlalchemy.exc import DBAPIError

        from app.services.tools.registry import ToolRegistry

        async with env["sessions"]() as session:
            agent = (
                await session.execute(select(Agent).where(Agent.id == env["agent"].id))
            ).scalar_one()
            agent.embed_settings = {"allow_tools": True}
            await session.commit()

        async def boom(*_: Any, **__: Any) -> Any:
            raise DBAPIError(
                "SELECT * FROM contacts WHERE phone_number = :phone",
                {"phone": "+15550100042"},
                Exception("driver says +15550100042"),
            )

        monkeypatch.setattr(ToolRegistry, "execute_tool", boom)
        monkeypatch.setattr(
            ToolRegistry, "get_all_tool_definitions", lambda *_a, **_k: [{"name": "crm_search"}]
        )
        async with _client() as client:
            response = await client.post(
                self._url(env),
                headers={"Origin": CUSTOMER, "X-Embed-Session": self._session(env)},
                json={"tool_name": "crm_search", "arguments": {}},
            )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["success"] is False
        for leak in ("+15550100042", "SELECT", "contacts", "phone_number"):
            assert leak not in response.text


class TestEmbedTranscript:
    @pytest.mark.asyncio
    async def test_without_a_session_nothing_is_written(self, env: dict[str, Any]) -> None:
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/transcript",
                headers={"Origin": CUSTOMER},
                json={"session_id": "x", "transcript": "[User]: hello", "duration_seconds": 5},
            )
        assert response.status_code == 401
        async with env["sessions"]() as session:
            rows = (await session.execute(select(CallRecord))).scalars().all()
        assert rows == []

    @pytest.mark.asyncio
    async def test_a_session_saves_a_record_under_the_servers_own_session_id(
        self, env: dict[str, Any]
    ) -> None:
        minted = mint_embed_session(agent_id=str(env["agent"].id), site="shop.example.com")
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/transcript",
                headers={"Origin": CUSTOMER, "X-Embed-Session": minted.token},
                json={
                    "session_id": "chosen-by-the-browser",
                    "transcript": "[User]: hello",
                    "duration_seconds": 5,
                },
            )
        assert response.status_code == 200, response.text
        async with env["sessions"]() as session:
            record = (await session.execute(select(CallRecord))).scalar_one()
        assert record.provider_call_id == f"embed-{minted.session_id}"
        assert record.agent_id == env["agent"].id


class TestEmbedTranscriptLimit:
    async def _post(self, env: dict[str, Any], transcript: str) -> Any:
        minted = mint_embed_session(agent_id=str(env["agent"].id), site="shop.example.com")
        async with _client() as client:
            return await client.post(
                f"/api/public/embed/{env['agent'].public_id}/transcript",
                headers={"Origin": CUSTOMER, "X-Embed-Session": minted.token},
                json={"session_id": "s", "transcript": transcript, "duration_seconds": 5},
            )

    @pytest.mark.asyncio
    async def test_a_transcript_over_the_limit_is_stored_cut_with_one_marker(
        self, env: dict[str, Any]
    ) -> None:
        over = TRANSCRIPT_MAX_CHARS + 1_000

        response = await self._post(env, "x" * over)

        assert response.status_code == 200, response.text
        async with env["sessions"]() as session:
            record = (await session.execute(select(CallRecord))).scalar_one()
        kept = TRANSCRIPT_MAX_CHARS - MARKER_RESERVE
        assert record.transcript == "x" * kept + "\n" + truncation_marker(over - kept)

    @pytest.mark.asyncio
    async def test_an_emoji_heavy_transcript_at_the_limit_fits_the_body_through_the_client_encoder(
        self, env: dict[str, Any]
    ) -> None:
        """200,000 four-byte characters, encoded the way a browser's JSON.stringify
        does (UTF-8, unescaped): 800 KB, well inside 2 MiB, and stored whole."""
        transcript = "\U0001f600" * TRANSCRIPT_MAX_CHARS
        body = json.dumps(
            {"session_id": "s", "transcript": transcript, "duration_seconds": 5},
            ensure_ascii=False,
        ).encode()
        assert len(body) < MAX_JSON_BODY_BYTES

        minted = mint_embed_session(agent_id=str(env["agent"].id), site="shop.example.com")
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/transcript",
                headers={
                    "Origin": CUSTOMER,
                    "X-Embed-Session": minted.token,
                    "Content-Type": "application/json",
                },
                content=body,
            )

        assert response.status_code == 200, response.text
        async with env["sessions"]() as session:
            record = (await session.execute(select(CallRecord))).scalar_one()
        assert record.transcript == transcript

    @pytest.mark.asyncio
    async def test_a_python_client_that_escapes_every_emoji_is_refused_413_not_stored(
        self, env: dict[str, Any]
    ) -> None:
        """json.dumps() escapes an astral character as 12 bytes, so a transcript of
        200,000 of them is 2.4 MB. The body cap refuses it; the browser clients
        never produce that encoding."""
        body = json.dumps(
            {"session_id": "s", "transcript": "\U0001f600" * TRANSCRIPT_MAX_CHARS}
        ).encode()
        assert len(body) > MAX_JSON_BODY_BYTES

        minted = mint_embed_session(agent_id=str(env["agent"].id), site="shop.example.com")
        async with _client() as client:
            response = await client.post(
                f"/api/public/embed/{env['agent'].public_id}/transcript",
                headers={
                    "Origin": CUSTOMER,
                    "X-Embed-Session": minted.token,
                    "Content-Type": "application/json",
                },
                content=body,
            )

        assert response.status_code == 413

    @pytest.mark.asyncio
    async def test_a_transcript_at_the_limit_is_stored_whole(self, env: dict[str, Any]) -> None:
        transcript = "x" * TRANSCRIPT_MAX_CHARS

        response = await self._post(env, transcript)

        assert response.status_code == 200, response.text
        async with env["sessions"]() as session:
            record = (await session.execute(select(CallRecord))).scalar_one()
        assert record.transcript == transcript


class TestEmbedSocket:
    def _path(self, env: dict[str, Any]) -> str:
        return f"/ws/public/embed/{env['agent'].public_id}"

    async def _refused(self, env: dict[str, Any], query: str) -> None:
        async with ASGIWebSocketClient(app, self._path(env), query_string=query) as ws:
            assert not ws.accepted, "an embed socket was accepted without a valid session"
            assert ws.close_code == EMBED_SESSION_REJECTED
        assert _FakeRealtimeSession.opened == 0

    @pytest.mark.asyncio
    async def test_no_session_no_socket(self, env: dict[str, Any]) -> None:
        await self._refused(env, "")

    @pytest.mark.asyncio
    async def test_a_made_up_session_is_refused(self, env: dict[str, Any]) -> None:
        await self._refused(env, "session=abc.123.def")

    @pytest.mark.asyncio
    async def test_a_session_minted_for_one_site_does_not_open_from_another(
        self, env: dict[str, Any]
    ) -> None:
        token = mint_embed_session(agent_id=str(env["agent"].id), site="shop.example.com").token
        await self._refused(env, f"session={token}&parent_origin={STRANGER}")

    @pytest.mark.asyncio
    async def test_a_valid_session_opens_one_socket_and_only_one(self, env: dict[str, Any]) -> None:
        token = mint_embed_session(agent_id=str(env["agent"].id), site=DIRECT).token

        async with ASGIWebSocketClient(app, self._path(env), query_string=f"session={token}") as ws:
            assert ws.accepted
            ready = await ws.receive_json()
            assert ready is not None
            assert ready["type"] == "session.ready"
        assert _FakeRealtimeSession.opened == 1
        # Tools are off for embedded sessions until the owner allows them, so
        # the model is given none to call.
        assert _FakeRealtimeSession.configs[0]["enabled_tools"] == []

        async with ASGIWebSocketClient(app, self._path(env), query_string=f"session={token}") as ws:
            assert not ws.accepted, "the same session opened a second model session"
            assert ws.close_code == EMBED_SESSION_REJECTED
        assert _FakeRealtimeSession.opened == 1

    @pytest.mark.asyncio
    async def test_when_the_claim_store_is_down_the_socket_is_refused(
        self, env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _down() -> Any:
            raise ConnectionError("redis is unreachable")

        monkeypatch.setattr(stream_token_use, "_store", _down)
        token = mint_embed_session(agent_id=str(env["agent"].id), site=DIRECT).token
        await self._refused(env, f"session={token}")
