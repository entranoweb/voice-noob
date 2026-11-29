"""A live call holds no database connection, and a call's row always gets closed.

A call lasts minutes. The media-stream handlers used to keep one request-scoped
session for all of it, and a session that has run a statement holds its pooled
connection until it commits or closes, so with ``pool_size + max_overflow``
calls in progress every other request (webhooks, the dashboard) waited for a
call to end. These tests run the real endpoints against a pool of exactly one
connection: a call is live, and an ordinary request must still get that
connection promptly.

Also here, from the review of the change that made the stream end close the
row: the duration is measured from the start frame on a monotonic clock, a row
whose setup failed before the start frame is closed failed, and a campaign
update that raises after the row went terminal is logged and does not take the
QA evaluation with it.
"""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api import telephony_ws
from app.db.session import get_db, get_db_scope
from app.main import app
from app.models.call_record import CallStatus
from app.services.gpt_realtime import RealtimeConnectError
from tests.websocket.test_call_bridge_teardown import (
    CARRIERS,
    _carrier_closed,
    _closed_within,
    _LiveSession,
    _session,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    open_call,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)
from tests.websocket.test_call_record_on_stream_end import qa_triggers  # noqa: F401

if TYPE_CHECKING:
    import uuid
    from collections.abc import AsyncIterator

POOL_TIMEOUT_S = 1.0
# Long enough for a healthy pool to answer, short of the call's own length.
REQUEST_BUDGET_S = 2.0


@pytest_asyncio.fixture
async def one_connection_pool(test_engine: Any) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    """The application's sessions, drawn from a pool of exactly one connection.

    On the suite's Postgres schema: pool exhaustion is a pool property, and the
    suite's own engine is a NullPool that can never run out.
    """
    url = os.environ.get("TEST_DATABASE_URL")
    assert url, "this test needs Postgres: set TEST_DATABASE_URL"
    async with test_engine.connect() as conn:
        schema = (await conn.execute(text("select current_schema()"))).scalar_one()
    engine = create_async_engine(
        url,
        pool_size=1,
        max_overflow=0,
        pool_timeout=POOL_TIMEOUT_S,
        connect_args={"server_settings": {"search_path": schema}},
    )
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _get_db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = _get_db
    app.dependency_overrides[get_db_scope] = lambda: maker
    yield maker
    await engine.dispose()


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestALiveCallHoldsNoConnection:
    @pytest.mark.asyncio
    async def test_an_ordinary_request_gets_the_only_connection_while_a_call_is_live(
        self,
        open_call: Any,  # noqa: F811
        one_connection_pool: async_sessionmaker[AsyncSession],
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            await asyncio.sleep(0.1)  # the audio loop is running
            assert not _session().closed.is_set(), "the call must still be live"

            async def _ordinary_request() -> int:
                async with one_connection_pool() as db:
                    return int((await db.execute(text("select 1"))).scalar_one())

            # Fails with a pool timeout (or the budget) if the call keeps the
            # connection its setup read the agent on.
            got = await asyncio.wait_for(_ordinary_request(), timeout=REQUEST_BUDGET_S)
            assert got == 1

            await call.stop()
            await _carrier_closed(call, deadline_s=2.0)
            await _closed_within(_session(), 2.0)

        record = await open_call.record()
        assert record.status == CallStatus.COMPLETED.value


class TestCallClock:
    def test_a_clock_that_never_started_reads_zero(self) -> None:
        assert telephony_ws._CallClock().elapsed() == 0.0

    def test_elapsed_runs_from_start_and_not_from_construction(self) -> None:
        now = [100.0]
        clock = telephony_ws._CallClock(lambda: now[0])
        now[0] = 150.0  # setup took 50 seconds
        clock.start()
        now[0] = 152.5
        assert clock.elapsed() == 2.5

    def test_a_second_start_does_not_move_it(self) -> None:
        now = [10.0]
        clock = telephony_ws._CallClock(lambda: now[0])
        clock.start()
        now[0] = 12.0
        clock.start()
        now[0] = 13.0
        assert clock.elapsed() == 3.0

    def test_it_is_never_negative(self) -> None:
        now = [10.0]
        clock = telephony_ws._CallClock(lambda: now[0])
        clock.start()
        now[0] = 9.0
        assert clock.elapsed() == 0.0

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("measured", "stored"), [(0.4, 0), (1.4, 1), (1.6, 2), (59.5, 60), (-3.0, 0)]
    )
    async def test_the_row_gets_the_duration_rounded_and_never_below_zero(
        self, monkeypatch: pytest.MonkeyPatch, measured: float, stored: int
    ) -> None:
        seen: list[int] = []

        async def _finish(_db: Any, **kwargs: Any) -> bool:
            seen.append(kwargs["duration_seconds"])
            return True

        class _Scope:
            async def __aenter__(self) -> None:
                return None

            async def __aexit__(self, *_: object) -> None:
                return None

        monkeypatch.setattr(telephony_ws, "finish_call_from_stream", _finish)
        await telephony_ws._close_call_record(
            provider="telnyx",
            record_key="call-1",
            agent_id="00000000-0000-0000-0000-000000000001",
            failed=False,
            duration_seconds=measured,
            db_scope=_Scope,  # type: ignore[arg-type]
            log=structlog.get_logger(),
        )
        assert seen == [stored]


class TestDurationFromTheStartFrame:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("open_call", ["telnyx"], indirect=True)
    async def test_setup_before_the_start_frame_is_not_part_of_the_duration(
        self,
        open_call: Any,  # noqa: F811
        qa_triggers: list[uuid.UUID],  # noqa: F811
    ) -> None:
        # The handler is entered, then the model connect takes 1.6 s, and only
        # then is the start frame handled; the caller hung up straight after.
        # Measured from handler entry that is a 1 s call (int-truncated).
        _LiveSession.enter_delay_s = 1.6
        async with open_call.call() as call:
            await call.media()
            await call.stop()
            await _carrier_closed(call, deadline_s=3.0)
            await _closed_within(_session(), 2.0)
        await asyncio.sleep(0.1)

        record = await open_call.record()
        assert record.status == CallStatus.COMPLETED.value
        assert record.duration_seconds == 0


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestSetupFailureClosesTheRow:
    @pytest.mark.asyncio
    async def test_a_realtime_connect_that_fails_ends_the_row_failed_not_ringing(
        self,
        open_call: Any,  # noqa: F811
        qa_triggers: list[uuid.UUID],  # noqa: F811
    ) -> None:
        _LiveSession.fail_on_enter = True
        async with open_call.call() as call:
            await _carrier_closed(call, deadline_s=3.0)
        await asyncio.sleep(0.2)

        record = await open_call.record()
        assert record.status == CallStatus.FAILED.value
        assert record.ended_at is not None
        assert qa_triggers == []


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestUnavailableModelEndsTheCallWithAReason:
    @pytest.mark.asyncio
    async def test_a_refused_handshake_closes_the_stream_1011_and_fails_the_row(
        self,
        open_call: Any,  # noqa: F811
        qa_triggers: list[uuid.UUID],  # noqa: F811
    ) -> None:
        _LiveSession.fail_on_enter = True
        _LiveSession.enter_error = RealtimeConnectError("rate_limit_exceeded", 429)
        async with open_call.call() as call:
            await _carrier_closed(call, deadline_s=3.0)
            assert call.ws.close_code == 1011
        await asyncio.sleep(0.2)

        record = await open_call.record()
        assert record.status == CallStatus.FAILED.value
        assert qa_triggers == []


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCampaignUpdateFailureIsNotSilent:
    @pytest.mark.asyncio
    async def test_it_is_logged_with_the_call_id_and_qa_still_runs(
        self,
        open_call: Any,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        qa_triggers: list[uuid.UUID],  # noqa: F811
    ) -> None:
        async def _boom(**_: Any) -> None:
            message = "campaign update failed"
            raise RuntimeError(message)

        monkeypatch.setattr("app.api.telephony.update_campaign_contact_from_call", _boom)
        # The module's logger may already be bound and cached by an earlier test
        # (capture_logs cannot see those), so give it one that records.
        logs: list[dict[str, Any]] = []

        def _record(_logger: Any, method: str, event_dict: Any) -> Any:
            logs.append({**event_dict, "log_level": method})
            raise structlog.DropEvent

        monkeypatch.setattr(
            "app.api.telephony.logger", structlog.wrap_logger(None, processors=[_record])
        )
        async with open_call.call() as call:
            await call.media()
            await call.stop()
            await _carrier_closed(call, deadline_s=2.0)
            await _closed_within(_session(), 2.0)
        await asyncio.sleep(0.2)

        record = await open_call.record()
        assert record.status == CallStatus.COMPLETED.value
        failed = [e for e in logs if e.get("event") == "campaign_update_after_stream_end_failed"]
        assert len(failed) == 1
        assert failed[0]["log_level"] == "error"
        assert failed[0]["call_id"] == str(record.id)
        assert qa_triggers == [record.id]


class TestToolCallsUseTheirOwnSession:
    @pytest.mark.asyncio
    async def test_a_tool_runs_on_a_short_session_and_returns_the_connection(
        self,
        one_connection_pool: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.services.gpt_realtime import GPTRealtimeSession
        from app.services.tools.registry import ToolRegistry

        session = GPTRealtimeSession(
            None,
            1,
            {"enabled_tools": ["crm"], "enabled_tool_ids": {"crm": ["search_customer"]}},
            db_scope=one_connection_pool,
        )
        session.tool_registry = ToolRegistry(None, 1)  # type: ignore[arg-type]
        ran_on: list[Any] = []

        async def _execute(self: ToolRegistry, _name: str, _args: dict[str, Any]) -> dict[str, Any]:
            # A query, so the session really takes the pool's only connection.
            await self.db.execute(text("select 1"))
            ran_on.append(self.db)
            return {"success": True}

        monkeypatch.setattr(ToolRegistry, "execute_tool", _execute)

        for _ in range(3):  # the second and third calls would time out if held
            result = await asyncio.wait_for(
                session.handle_tool_call({"name": "search_customer", "arguments": {}}),
                timeout=REQUEST_BUDGET_S,
            )
            assert result == {"success": True}

        assert len({id(db) for db in ran_on}) == 3, "each tool call gets its own session"

    @pytest.mark.asyncio
    async def test_tool_calls_leave_no_integration_client_open(
        self,
        one_connection_pool: async_sessionmaker[AsyncSession],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Each call's registry builds its integration clients lazily; none may outlive it."""
        from app.services.gpt_realtime import GPTRealtimeSession
        from app.services.tools.registry import ToolRegistry

        session = GPTRealtimeSession(
            None,
            1,
            {"enabled_tools": ["crm"], "enabled_tool_ids": {"crm": ["search_customer"]}},
            db_scope=one_connection_pool,
        )
        creds = {"gohighlevel": {"access_token": "t", "location_id": "loc"}}
        session.tool_registry = ToolRegistry(None, 1, integrations=creds)  # type: ignore[arg-type]
        opened: list[Any] = []

        async def _execute(self: ToolRegistry, _name: str, _args: dict[str, Any]) -> dict[str, Any]:
            tools = self._get_ghl_tools()
            assert tools is not None
            opened.append(await tools._get_client())
            return {"success": True}

        monkeypatch.setattr(ToolRegistry, "execute_tool", _execute)

        for _ in range(3):
            await session.handle_tool_call({"name": "search_customer", "arguments": {}})

        assert len(opened) == 3
        assert all(client.is_closed for client in opened)
