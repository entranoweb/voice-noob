"""A call's tool executions are stored and readable through the call API.

Before this, the bridge handed tool calls to OpenTelemetry spans only: the tool's
result was never stored and the API could not say what a tool did on a call.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.auth import user_id_to_uuid
from app.models.agent import Agent
from app.models.call_record import CallRecord, CallStatus
from app.services.call_context import load_call_context
from app.services.gpt_realtime import GPTRealtimeSession

if TYPE_CHECKING:
    from httpx import AsyncClient

    from app.models.user import User


class _Call:
    def __init__(self, record_id: uuid.UUID, provider_call_id: str, agent_id: uuid.UUID) -> None:
        self.id = record_id
        self.provider_call_id = provider_call_id
        self.agent_id = agent_id


async def _make_call(
    maker: async_sessionmaker[AsyncSession],
    user: User,
    *,
    owner_uuid: uuid.UUID | None = None,
    provider: str = "telnyx",
    provider_call_id: str | None = None,
    turns: list[dict[str, Any]] | None = None,
    termination_reason: str | None = None,
) -> _Call:
    record_id = uuid.uuid4()
    provider_call_id = provider_call_id or f"v3:{record_id.hex[:12]}"
    async with maker() as session:
        agent = Agent(
            user_id=user.id,
            name="Test receptionist",
            system_prompt="You answer the phone.",
            pricing_tier="premium",
            is_active=True,
            enabled_tools=["crm"],
            enabled_tool_ids={},
        )
        session.add(agent)
        await session.commit()
        session.add(
            CallRecord(
                id=record_id,
                user_id=owner_uuid or user_id_to_uuid(user.id),
                agent_id=agent.id,
                provider=provider,
                provider_call_id=provider_call_id,
                direction="inbound",
                status=CallStatus.COMPLETED.value,
                from_number="+447700900123",
                to_number="+447700900456",
                duration_seconds=30,
                started_at=datetime.now(UTC) - timedelta(seconds=20),
                turns=turns,
                termination_reason=termination_reason,
            )
        )
        await session.commit()
        return _Call(record_id, provider_call_id, agent.id)


async def _session_on_call(
    maker: async_sessionmaker[AsyncSession], call: _Call, user: User
) -> GPTRealtimeSession:
    session = GPTRealtimeSession(
        db=None, user_id=user.id, agent_config={}, workspace_id=None, db_scope=maker
    )
    session.connection = MagicMock()
    session.connection.conversation.item.create = AsyncMock()
    session.connection.response.create = AsyncMock()
    async with maker() as db:
        context = await load_call_context(
            db, provider="telnyx", call_id=call.provider_call_id, agent_id=call.agent_id
        )
    session.set_call_context(context)
    return session


def _event(name: str = "search_customer", arguments: Any = None) -> Any:
    raw = json.dumps({"query": "Alex"} if arguments is None else arguments)
    return SimpleNamespace(call_id="fc-1", name=name, arguments=raw)


@pytest.fixture
def maker(test_engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)


class TestToolEventsAreReadableThroughTheApi:
    @pytest.mark.asyncio
    async def test_a_tool_that_ran_during_a_call_is_returned_with_its_result(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True, "contact": {"id": 7, "first_name": "Alex"}}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        body = (await client.get(f"/api/v1/calls/{call.id}")).json()

        assert [e["tool_name"] for e in body.get("tool_events", [])] == ["search_customer"]
        stored = body["tool_events"][0]
        assert stored["arguments"] == {"query": "Alex"}
        assert stored["ok"] is True
        assert stored["error"] is None
        assert json.loads(stored["result_summary"])["contact"]["id"] == 7
        # The call started ~20 s before the tool did.
        assert 15_000 < stored["offset_ms"] < 60_000
        assert stored["duration_ms"] >= 0

    @pytest.mark.asyncio
    async def test_turns_and_end_reason_are_in_the_response(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        turns = [{"index": 0, "caller_text": "hi"}]
        call = await _make_call(maker, user, turns=turns, termination_reason="agent_ended")

        body = (await client.get(f"/api/v1/calls/{call.id}")).json()

        assert body["turns"] == turns
        assert body["termination_reason"] == "agent_ended"
        assert body["tool_events"] == []

    @pytest.mark.asyncio
    async def test_unrecorded_turns_stay_null_not_empty(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)

        body = (await client.get(f"/api/v1/calls/{call.id}")).json()

        assert body["turns"] is None
        assert body["termination_reason"] is None

    @pytest.mark.asyncio
    async def test_the_list_does_not_carry_turns_or_tool_events(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        await _make_call(maker, user, turns=[{"index": 0}])

        body = (await client.get("/api/v1/calls")).json()

        assert "turns" not in body["calls"][0]
        assert "tool_events" not in body["calls"][0]


class TestOkIsNeverInvented:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "result",
        [
            {"success": False, "error": "no such contact"},
            {"error": "boom"},
            {"success": True, "error": "but it said this"},
            {"result": "no success key at all"},
            {},
        ],
    )
    async def test_a_result_that_does_not_say_success_is_not_ok(
        self,
        result: dict[str, Any],
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return result

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert [e["ok"] for e in events] == [False]
        assert events[0]["error"]

    @pytest.mark.asyncio
    async def test_a_timeout_is_recorded_as_a_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        monkeypatch.setattr("app.services.gpt_realtime.settings.TOOL_CALL_TIMEOUT_S", 0.05)
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def hang(_: dict[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(30)
            return {"success": True}

        session.handle_tool_call = hang  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert [e["ok"] for e in events] == [False]
        assert "timed out" in events[0]["error"]

    @pytest.mark.asyncio
    async def test_a_tool_that_raises_is_recorded_as_failed(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def boom(_: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("clinic system down for +447700900999")

        session.handle_tool_call = boom  # type: ignore[method-assign]
        result = await session.handle_function_call_event(_event())

        assert result["success"] is False
        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert [e["ok"] for e in events] == [False]
        assert "+447700900999" not in json.dumps(events)  # the message is never stored

    @pytest.mark.asyncio
    async def test_unparseable_arguments_are_recorded_as_a_failure(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)
        event = SimpleNamespace(call_id="fc-2", name="book_appointment", arguments="{not json")

        await session.handle_function_call_event(event)

        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert [(e["tool_name"], e["ok"]) for e in events] == [("book_appointment", False)]
        assert "not json" not in json.dumps(events)


class TestRecordingNeverBreaksTheCall:
    @pytest.mark.asyncio
    async def test_a_failing_write_is_counted_and_the_result_still_reaches_the_model(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        from app.monitoring.metrics import TOOL_EVENTS_DROPPED

        _, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        def broken() -> Any:
            raise ConnectionError("database is gone")

        session._recording_scope = broken
        before = TOOL_EVENTS_DROPPED._value.get()

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        result = await session.handle_function_call_event(_event())

        assert result == {"success": True}
        session.connection.response.create.assert_awaited_once()
        assert TOOL_EVENTS_DROPPED._value.get() == before + 1

    @pytest.mark.asyncio
    async def test_a_channel_with_no_call_record_writes_nothing(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        _, user = authenticated_test_client
        session = GPTRealtimeSession(db=None, user_id=user.id, agent_config={}, db_scope=maker)
        session.connection = MagicMock()
        session.connection.conversation.item.create = AsyncMock()
        session.connection.response.create = AsyncMock()

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        async with maker() as db:
            count = (
                await db.execute(sa.text("select count(*) from call_tool_events"))
            ).scalar_one()
        assert count == 0


class TestHangUpAndOrdering:
    @pytest.mark.asyncio
    async def test_a_hang_up_mid_tool_is_recorded_failed_and_the_cancellation_propagates(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)
        started = asyncio.Event()

        async def hang(_: dict[str, Any]) -> dict[str, Any]:
            started.set()
            await asyncio.sleep(30)
            return {"success": True}

        session.handle_tool_call = hang  # type: ignore[method-assign]
        task = asyncio.create_task(session.handle_function_call_event(_event()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert [(e["tool_name"], e["ok"], e["error"]) for e in events] == [
            ("search_customer", False, "CancelledError")
        ]

    @pytest.mark.asyncio
    async def test_the_invalid_json_reply_is_sent_before_the_record_is_written(
        self,
        monkeypatch: pytest.MonkeyPatch,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        _, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)
        order: list[str] = []
        session.connection.conversation.item.create = AsyncMock(
            side_effect=lambda **_: order.append("reply")
        )

        async def slow_record(*_: Any, **__: Any) -> None:
            order.append("record")

        monkeypatch.setattr("app.services.gpt_realtime.record_tool_event", slow_record)
        await session.handle_function_call_event(
            SimpleNamespace(call_id="fc-3", name="book_appointment", arguments="{bad")
        )

        assert order == ["reply", "record"]

    @pytest.mark.asyncio
    async def test_a_session_borrowed_from_the_caller_is_never_committed(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        _, user = authenticated_test_client
        call = await _make_call(maker, user)
        shared = MagicMock()
        shared.commit = AsyncMock()
        session = GPTRealtimeSession(db=shared, user_id=user.id, agent_config={})
        session.connection = MagicMock()
        session.connection.conversation.item.create = AsyncMock()
        session.connection.response.create = AsyncMock()
        async with maker() as db:
            session.set_call_context(
                await load_call_context(
                    db, provider="telnyx", call_id=call.provider_call_id, agent_id=call.agent_id
                )
            )

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        assert (await session.handle_function_call_event(_event()))["success"] is True

        shared.commit.assert_not_awaited()
        shared.add.assert_not_called()


async def _no_mark(_name: str) -> None:
    """The bridge's mark sender, which this test has no carrier socket for."""


class TestConcurrentToolsOnThePhoneBridge:
    @pytest.mark.asyncio
    async def test_two_concurrent_tools_in_one_turn_are_two_records_and_a_restored_answer_adds_none(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        from app.api import telephony_ws

        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)
        both_running = asyncio.Event()
        running = 0

        async def tool(args: dict[str, Any]) -> dict[str, Any]:
            nonlocal running
            running += 1
            if running == 2:
                both_running.set()
            await asyncio.wait_for(both_running.wait(), 2)  # proves they overlap
            return {"success": True, "echo": args["arguments"]["n"]}

        session.handle_tool_call = tool  # type: ignore[method-assign]

        async def run_tool(event: Any) -> bool:
            result = await session.execute_function_call(event)
            return result.get("action") == "end_call"

        tools = telephony_ws._ToolCalls(
            realtime_session=session,
            state=telephony_ws._BridgeState(),
            log=MagicMock(),
            run_tool=run_tool,
            on_end=lambda: None,
            playback=telephony_ws._Playback(),
            send_mark=_no_mark,
        )
        tools.start(SimpleNamespace(call_id="a", name="search_customer", arguments='{"n": 1}'))
        tools.start(SimpleNamespace(call_id="b", name="check_availability", arguments='{"n": 2}'))
        await asyncio.gather(*tools._tasks)

        # The provider rejects the one answer we asked for; it is asked for again.
        sent = next(iter(tools._sent))
        await tools.provider_error(event_id=sent, code="conversation_already_has_active_response")
        await tools.response_done()

        events = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"]
        assert sorted(e["tool_name"] for e in events) == ["check_availability", "search_customer"]
        assert all(e["ok"] for e in events)


class TestWhatIsStored:
    @pytest.mark.asyncio
    async def test_secrets_are_masked_and_long_values_capped(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True, "access_token": "tok-123", "notes": "n" * 10_000}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(
            _event(arguments={"api_key": "sk-secret", "nested": {"password": "pw"}, "q": "x" * 900})
        )

        stored = (await client.get(f"/api/v1/calls/{call.id}")).json()["tool_events"][0]
        text = json.dumps(stored)
        assert "sk-secret" not in text
        assert '"pw"' not in text
        assert "tok-123" not in text
        assert stored["arguments"]["api_key"] == "[redacted]"
        assert len(stored["arguments"]["q"]) < 600
        assert len(stored["result_summary"]) < 4100

    @pytest.mark.asyncio
    async def test_erasure_deletes_them_with_the_call(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        from app.services import data_protection

        _, user = authenticated_test_client
        call = await _make_call(maker, user)
        session = await _session_on_call(maker, call, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        async with maker() as db:
            counts = await data_protection.erase_account_data(db, user.id)
            await db.commit()
            left = (await db.execute(sa.text("select count(*) from call_tool_events"))).scalar_one()
        assert counts["call_tool_events"] == 1
        assert left == 0


class TestRetention:
    @pytest.mark.asyncio
    async def test_the_sweep_deletes_an_expired_calls_tool_events_and_keeps_a_recent_ones(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        from app.models.privacy_settings import PrivacySettings
        from app.services import data_protection

        _, user = authenticated_test_client
        old = await _make_call(maker, user)
        recent = await _make_call(maker, user)
        async with maker() as db:
            await db.execute(
                sa.text("update call_records set created_at = :t where id = :i"),
                {"t": datetime.now(UTC) - timedelta(days=90), "i": old.id},
            )
            db.add(PrivacySettings(user_id=user.id, data_retention_days=30))
            await db.commit()
        for call in (old, recent):
            session = await _session_on_call(maker, call, user)

            async def tool(_: dict[str, Any]) -> dict[str, Any]:
                return {"success": True}

            session.handle_tool_call = tool  # type: ignore[method-assign]
            await session.handle_function_call_event(_event())

        async with maker() as db:
            counts = await data_protection.cleanup_expired_data(db, user_id=user.id)
            await db.commit()
            kept = (
                (await db.execute(sa.text("select call_record_id from call_tool_events")))
                .scalars()
                .all()
            )
        assert counts["call_tool_events"] == 1
        assert kept == [recent.id]


class TestTenantScoping:
    @pytest.mark.asyncio
    async def test_another_users_call_is_a_404_by_id_and_by_carrier_id(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        foreign = await _make_call(
            maker, user, owner_uuid=uuid.uuid4(), provider_call_id="v3:foreign-1"
        )

        by_id = await client.get(f"/api/v1/calls/{foreign.id}")
        by_carrier = await client.get("/api/v1/calls/by-provider/v3:foreign-1")

        assert by_id.status_code == 404
        assert by_carrier.status_code == 404

    @pytest.mark.asyncio
    async def test_a_foreign_calls_tool_events_never_appear_on_ones_own_call(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        mine = await _make_call(maker, user)
        foreign = await _make_call(maker, user, owner_uuid=uuid.uuid4())
        session = await _session_on_call(maker, foreign, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        assert (await client.get(f"/api/v1/calls/{mine.id}")).json()["tool_events"] == []


class TestLookupByCarrierId:
    @pytest.mark.asyncio
    async def test_finds_the_call_with_its_tool_events(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        call = await _make_call(maker, user, provider_call_id="v3:abc-123")
        session = await _session_on_call(maker, call, user)

        async def tool(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = tool  # type: ignore[method-assign]
        await session.handle_function_call_event(_event())

        response = await client.get("/api/v1/calls/by-provider/v3:abc-123")

        assert response.status_code == 200
        body = response.json()
        assert body["id"] == str(call.id)
        assert [e["tool_name"] for e in body["tool_events"]] == ["search_customer"]

    @pytest.mark.asyncio
    async def test_unknown_id_is_404(
        self, authenticated_test_client: tuple[AsyncClient, User]
    ) -> None:
        client, _ = authenticated_test_client
        assert (await client.get("/api/v1/calls/by-provider/nope")).status_code == 404

    @pytest.mark.asyncio
    async def test_the_same_id_on_two_carriers_is_ambiguous_until_provider_is_given(
        self,
        authenticated_test_client: tuple[AsyncClient, User],
        maker: async_sessionmaker[AsyncSession],
    ) -> None:
        client, user = authenticated_test_client
        await _make_call(maker, user, provider="telnyx", provider_call_id="shared-id")
        twilio = await _make_call(maker, user, provider="twilio", provider_call_id="shared-id")

        assert (await client.get("/api/v1/calls/by-provider/shared-id")).status_code == 409
        pinned = await client.get("/api/v1/calls/by-provider/shared-id?provider=twilio")
        assert pinned.status_code == 200
        assert pinned.json()["id"] == str(twilio.id)
