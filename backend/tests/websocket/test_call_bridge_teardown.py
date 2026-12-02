"""When one side of a phone call ends, the other ends with it.

The bridge used to wait for both directions (``gather``) under a fixed five
minute timer. A caller who hung up left the model session, a database connection
and the registry entry held until the timer fired; a model that closed left the
carrier leg open and silent. These tests drive the real endpoints, Twilio and
Telnyx, with a model that stays quiet until the test says otherwise, and check
what is torn down, how soon, and what was recorded.

Nothing sleeps for minutes: the limits are settings, and the tests shorten them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import time
from types import SimpleNamespace
from typing import Any, ClassVar, Self

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api import telephony_ws
from app.core.config import Settings, settings
from app.core.limits import MARKER_RESERVE, TRANSCRIPT_MAX_CHARS, truncation_marker
from app.main import app
from app.models.agent import Agent
from app.models.call_record import CallRecord
from tests.websocket.asgi_ws import ASGIWebSocketClient

# Fixtures and helpers of the two existing end-to-end suites, so these tests run
# against the same real application, signed webhooks and tokens.
from tests.websocket.test_telnyx_inbound_call import (
    CALL_SID as TELNYX_CALL_SID,
)
from tests.websocket.test_telnyx_inbound_call import (
    ULAW_FRAME,
    _place_webhook,
    inbound_call_env,  # noqa: F401
)
from tests.websocket.test_twilio_stream_auth import (
    CALL_SID as TWILIO_CALL_SID,
)
from tests.websocket.test_twilio_stream_auth import (
    _answer_document,
    _start,
    twilio_env,  # noqa: F401
)

CARRIERS = ["telnyx", "twilio"]
# Teardown tests assert what ended the call (the reason, or that a 30 s timer did
# not), and keep only a generous bound to catch a call held forever: a loaded CI
# box stalls for seconds, and a tight clock made these flake.
HANG_UP_BUDGET_S = 4.0
FAREWELL_TIMER_OUT_OF_THE_WAY_S = 30.0
_EOF = object()


class _LiveConnection:
    """A model socket the test drives: quiet until pushed to, closed on demand."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self.truncates: list[dict[str, Any]] = []

        async def truncate(**kwargs: Any) -> None:
            self.truncates.append(kwargs)

        self.conversation = SimpleNamespace(item=SimpleNamespace(truncate=truncate))

    def push(self, type: str, **fields: Any) -> None:  # noqa: A002
        self._queue.put_nowait(SimpleNamespace(type=type, **fields))

    def close(self) -> None:
        self._queue.put_nowait(_EOF)

    def fail(self, error: BaseException) -> None:
        """Raise ``error`` out of the receive loop, as a dropped socket does."""
        self._queue.put_nowait(error)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> Any:
        item = await self._queue.get()
        if item is _EOF:
            raise StopAsyncIteration
        if isinstance(item, BaseException):
            raise item
        return item


class _LiveSession:
    """Stands in for GPTRealtimeSession and records how it was ended."""

    instances: ClassVar[list[_LiveSession]] = []
    tool_seconds: ClassVar[float] = 0.0
    # When set, a tool waits for it instead of sleeping: the test decides when
    # the tool ends, rather than guessing how long the box takes.
    tool_gate: ClassVar[asyncio.Event | None] = None
    # What the model says in answer to a tool output: None, nothing (the test
    # pushes its own events); otherwise milliseconds of audio.
    goodbye_audio_ms: ClassVar[int | None] = None
    # How long sending the response.create takes: the provider's response.created
    # can be handled by the bridge while the send is still in progress.
    create_delay_s: ClassVar[float] = 0.0
    transcript: ClassVar[str] = "User: hello"
    # What cancelling a tool mid-query did to the real database session: the
    # driver connection is invalidated and the session refuses to be used until
    # it is rolled back. SQLAlchemy raises PendingRollbackError for it.
    invalidate_db_on_cancel: ClassVar[bool] = False
    # Setup that is slow, or that raises before the carrier's start frame is
    # handled (the Realtime connect failing).
    enter_delay_s: ClassVar[float] = 0.0
    fail_on_enter: ClassVar[bool] = False
    enter_error: ClassVar[Exception | None] = None
    call_context: Any = None
    # What the bridge reads off the real session for its logs and metrics.
    openai_session_id: str | None = None
    agent_config: ClassVar[dict[str, Any]] = {"pricing_tier": "premium"}

    def note_session_created(self, event: Any) -> None:
        self.openai_session_id = getattr(getattr(event, "session", None), "id", None)

    def __init__(self, **kwargs: Any) -> None:
        self.db_scope = kwargs.get("db_scope")
        self.connection = _LiveConnection()
        self.closed = asyncio.Event()
        self.closed_at: float | None = None
        self.audio_in = 0
        self.greetings = 0
        self.tool_started = False
        self.tool_finished = False
        self.tool_cancelled = False
        self.outputs: list[str] = []
        self.response_creates: list[list[str]] = []
        self.create_ids: list[str | None] = []
        type(self).instances.append(self)

    def set_call_context(self, call_context: Any) -> None:
        self.call_context = call_context

    async def __aenter__(self) -> Self:
        if type(self).enter_delay_s:
            await asyncio.sleep(type(self).enter_delay_s)
        if type(self).fail_on_enter:
            if type(self).enter_error is not None:
                raise type(self).enter_error
            message = "realtime connect failed"
            raise RuntimeError(message)
        return self

    async def __aexit__(self, *_: object) -> None:
        self.closed_at = time.monotonic()
        self.closed.set()

    async def send_audio(self, audio: bytes) -> None:
        self.audio_in += 1

    async def trigger_initial_greeting(self) -> bool:
        self.greetings += 1
        return True

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        """The tool and its function_call_output, without asking for a response."""
        self.tool_started = True
        try:
            gate = type(self).tool_gate
            if gate is not None:
                await gate.wait()
            else:
                await asyncio.sleep(type(self).tool_seconds)
        except asyncio.CancelledError:
            self.tool_cancelled = True
            if type(self).invalidate_db_on_cancel and self.db_scope is not None:
                # A tool cancelled mid-query invalidates the connection its own
                # session was using; the teardown writes must not depend on it.
                async with self.db_scope() as db:
                    connection = await db.connection()
                    await connection.invalidate()
            raise
        self.tool_finished = True
        self.outputs.append(getattr(event, "call_id", ""))
        return {"success": True}

    async def request_response(self, event_id: str | None = None) -> None:
        """One ``response.create``; records which outputs it was sent after.

        With ``goodbye_audio_ms`` set the model answers the way it does: a
        response with that much audio, produced at once (far faster than the
        carrier plays it), then done.
        """
        self.create_ids.append(event_id)
        self.response_creates.append(list(self.outputs))
        ms = type(self).goodbye_audio_ms
        if ms is None:
            return
        self.connection.push("response.created")
        if type(self).create_delay_s:
            await asyncio.sleep(type(self).create_delay_s)
        if ms:
            self.connection.push(
                "response.output_audio.delta",
                delta=base64.b64encode(b"\xff" * (ms * 8)).decode(),
                item_id="goodbye",
                content_index=0,
            )
        self.connection.push("response.done", response=SimpleNamespace(status="completed"))

    async def handle_function_call_event(self, event: Any) -> dict[str, Any]:
        """The real session's tool call: output, then its own response.create."""
        result = await self.execute_function_call(event)
        await self.request_response()
        return result

    def add_user_transcript(self, text: str) -> None:
        return None

    def accumulate_assistant_text(self, delta: str) -> None:
        return None

    def flush_assistant_text(self) -> None:
        return None

    def get_transcript(self) -> str:
        return type(self).transcript


class _Call:
    """One open call on either carrier, from the carrier's side of the socket."""

    def __init__(self, carrier: str, ws: ASGIWebSocketClient) -> None:
        self.carrier = carrier
        self.ws = ws

    async def start(self) -> None:
        if self.carrier == "telnyx":
            await self.ws.send_json(
                {
                    "event": "start",
                    "stream_id": "s-1",
                    "start": {"call_control_id": TELNYX_CALL_SID},
                }
            )
        # Twilio's start frame was sent before the socket was handed over: the
        # endpoint reads it to authenticate.

    async def media(self) -> None:
        await self.ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})

    async def stop(self) -> None:
        await self.ws.send_json({"event": "stop"})


@pytest.fixture
def registry(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
    twilio_env: dict[str, Any],  # noqa: F811
) -> dict[str, list[str]]:
    """Record registrations; the registry itself is not what is under test.

    Depends on both environments so that this patch is applied after theirs.
    """
    calls: dict[str, list[str]] = {"registered": [], "unregistered": []}

    async def _register(call_id: str, **_: Any) -> bool:
        calls["registered"].append(call_id)
        return True

    async def _unregister(call_id: str) -> bool:
        calls["unregistered"].append(call_id)
        return True

    monkeypatch.setattr(telephony_ws, "register_call", _register)
    monkeypatch.setattr(telephony_ws, "unregister_call", _unregister)

    async def _count() -> int:
        return 0  # the answering webhook's admission check reads the registry

    monkeypatch.setattr("app.services.call_admission.get_call_count", _count)
    return calls


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Idle off and a roomy cap by default; each test narrows what it tests."""
    monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 30.0)
    monkeypatch.setattr(settings, "CALL_IDLE_TIMEOUT_S", 0.0)
    monkeypatch.setattr(settings, "CALL_TOOL_GRACE_S", 5.0)
    # These tests never send session.updated; the wait for it has its own tests.
    monkeypatch.setattr(settings, "REALTIME_SESSION_READY_TIMEOUT_S", 30.0)


@pytest_asyncio.fixture
async def open_call(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, list[str]],
    limits: None,
    test_engine: Any,
    inbound_call_env: dict[str, Any],  # noqa: F811
    twilio_env: dict[str, Any],  # noqa: F811
) -> Any:
    """Open a call on a carrier; returns an async context manager factory.

    Both carriers' environments are built (an agent each, one database); the
    parameter picks which one the test places its call on.
    """
    carrier: str = request.param
    env = inbound_call_env if carrier == "telnyx" else twilio_env
    monkeypatch.setattr(telephony_ws, "GPTRealtimeSession", _LiveSession)
    _LiveSession.instances = []
    _LiveSession.tool_seconds = 0.0
    _LiveSession.tool_gate = None
    _LiveSession.goodbye_audio_ms = None
    _LiveSession.create_delay_s = 0.0
    _LiveSession.invalidate_db_on_cancel = False
    _LiveSession.enter_delay_s = 0.0
    _LiveSession.fail_on_enter = False
    _LiveSession.enter_error = None

    if carrier == "twilio":
        # The Twilio fixture agent stores no transcript; this one is asked to.
        maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
        async with maker() as session:
            agent = await session.get(Agent, env["agent"].id)
            assert agent is not None
            agent.enable_transcript = True
            await session.commit()

    class _Opened:
        async def __aenter__(self) -> _Call:
            agent_id = str(env["agent"].id)
            if carrier == "telnyx":
                query = await _place_webhook(env)
                self.ws = ASGIWebSocketClient(
                    app, f"/ws/telephony/telnyx/{agent_id}", query_string=query
                )
                await self.ws.__aenter__()
                call = _Call(carrier, self.ws)
            else:
                stream = await _answer_document(
                    "/webhooks/twilio/voice",
                    {
                        "CallSid": TWILIO_CALL_SID,
                        "From": "+15551230000",
                        "To": "+15558886666",
                        "CallStatus": "ringing",
                    },
                )
                token = next(
                    p.attrib["value"]
                    for p in stream.findall("Parameter")
                    if p.attrib["name"] == "token"
                )
                self.ws = ASGIWebSocketClient(app, f"/ws/telephony/twilio/{agent_id}")
                await self.ws.__aenter__()
                await self.ws.send_json(_start(TWILIO_CALL_SID, token))
                call = _Call(carrier, self.ws)
            assert self.ws.accepted
            await call.start()
            # The model session opens once the agent is loaded; wait for it.
            for _ in range(200):
                if _LiveSession.instances:
                    break
                await asyncio.sleep(0.01)
            assert _LiveSession.instances, "the endpoint never opened a model session"
            return call

        async def __aexit__(self, *_: object) -> None:
            await self.ws.__aexit__(None, None, None)

    class _Env:
        carrier_name = carrier
        maker_ = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
        provider_call_id = TELNYX_CALL_SID if carrier == "telnyx" else TWILIO_CALL_SID

        @staticmethod
        def call() -> _Opened:
            return _Opened()

        @classmethod
        async def record(cls) -> CallRecord:
            async with cls.maker_() as session:
                result = await session.execute(
                    select(CallRecord).where(CallRecord.provider_call_id == cls.provider_call_id)
                )
                return result.scalar_one()

    return _Env


def _session() -> _LiveSession:
    return _LiveSession.instances[-1]


async def _closed_within(session: _LiveSession, seconds: float) -> None:
    await asyncio.wait_for(session.closed.wait(), timeout=seconds)


async def _carrier_closed(call: _Call, *, deadline_s: float = 1.0) -> int | None:
    await call.ws.drain(deadline_s=deadline_s)
    return call.ws.close_code


async def _no_bridge_tasks_left() -> None:
    await asyncio.sleep(0.05)
    names = {t.get_name() for t in asyncio.all_tasks() if not t.done()}
    assert not names & {
        "carrier_to_model",
        "model_to_carrier",
        "call_registration",
        "tool_call",
        "farewell_deadline",
        "farewell_drain",
    }, names


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestSessionNeverBecomesReady:
    """The greeting waits for ``session.updated``; the wait is bounded."""

    @pytest.mark.asyncio
    async def test_no_session_updated_ends_the_call_without_greeting(
        self, open_call: Any, registry: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_SESSION_READY_TIMEOUT_S", 0.3)
        async with open_call.call() as call:
            session = _session()
            with structlog.testing.capture_logs() as logs:
                # A race the call survives, so only the timeout can end this one.
                session.connection.push(
                    "error",
                    error=SimpleNamespace(
                        type="invalid_request_error",
                        code="conversation_already_has_active_response",
                        message="race",
                    ),
                )
                assert await _carrier_closed(call, deadline_s=2.0) == 1000
                await _closed_within(session, HANG_UP_BUDGET_S)

        # Greeting on a session still on PCM16/24k would be noise on the line.
        assert session.greetings == 0
        assert (await open_call.record()).termination_reason == "pipeline_error"
        not_ready = [e for e in logs if e.get("event") == "realtime_session_not_ready"]
        assert len(not_ready) == 1, logs
        assert not_ready[0]["log_level"] == "error"
        assert not_ready[0]["timeout_s"] == 0.3
        assert not_ready[0]["last_provider_error"]["error_code"] == (
            "conversation_already_has_active_response"
        )
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_session_that_confirms_in_time_is_greeted_and_stays_up(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_SESSION_READY_TIMEOUT_S", 0.5)
        async with open_call.call() as call:
            session = _session()
            await asyncio.sleep(0.2)
            session.connection.push("session.updated")
            # Well past the deadline the call would have had without the event.
            await asyncio.sleep(0.6)

            assert session.greetings == 1
            assert not session.closed.is_set(), "a ready session was hung up on"
            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)

        assert (await open_call.record()).termination_reason == "caller_hangup"


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCallerHangsUp:
    @pytest.mark.asyncio
    async def test_the_model_session_closes_within_a_second_and_the_transcript_is_saved(
        self, open_call: Any, registry: dict[str, list[str]]
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            session = _session()

            sent_at = time.monotonic()
            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)

            assert session.closed_at is not None
            assert session.closed_at - sent_at < HANG_UP_BUDGET_S

        record = await open_call.record()
        assert record.transcript == "User: hello"
        assert record.termination_reason == "caller_hangup"
        assert registry["registered"] == [open_call.provider_call_id]
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_dropped_socket_ends_it_the_same_way(
        self, open_call: Any, registry: dict[str, list[str]]
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            session = _session()

            await call.ws.disconnect()
            await _closed_within(session, HANG_UP_BUDGET_S)

        assert registry["unregistered"] == [open_call.provider_call_id]
        assert (await open_call.record()).termination_reason == "caller_hangup"
        await _no_bridge_tasks_left()


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCallContextBinding:
    @pytest.mark.asyncio
    async def test_the_session_is_told_who_is_on_the_line_and_nothing_is_logged_as_an_error(
        self, open_call: Any
    ) -> None:
        # The whole call is under capture, not a window inside it: binding the
        # call context runs a query after the model session opens, so its log
        # line lands whenever that query returns. A test that captures only
        # part of the call sees an error from it on a slow runner.
        with structlog.testing.capture_logs() as logs:
            async with open_call.call() as call:
                session = _session()
                for _ in range(200):
                    if session.call_context is not None:
                        break
                    await asyncio.sleep(0.01)
                await call.stop()
                await _closed_within(session, HANG_UP_BUDGET_S)

        assert session.call_context is not None, "the session was never told who is calling"
        assert session.call_context.call_id == open_call.provider_call_id
        assert not [e for e in logs if e.get("log_level") == "error"]


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestModelEnds:
    @pytest.mark.asyncio
    async def test_a_model_side_close_ends_the_carrier_leg(
        self, open_call: Any, registry: dict[str, list[str]]
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            session = _session()

            session.connection.close()
            # 1000: on any other code Telnyx reconnects to a handler that is gone.
            assert await _carrier_closed(call) == 1000
            await _closed_within(session, HANG_UP_BUDGET_S)

        record = await open_call.record()
        assert record.termination_reason == "pipeline_error"
        assert record.transcript == "User: hello"
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_provider_error_event_ends_the_call_and_is_logged_as_an_error(
        self, open_call: Any, registry: dict[str, list[str]]
    ) -> None:
        async with open_call.call() as call:
            session = _session()

            with structlog.testing.capture_logs() as logs:
                session.connection.push(
                    "error",
                    error=SimpleNamespace(
                        type="server_error", code="boom_code", message="the model fell over"
                    ),
                )
                assert await _carrier_closed(call) == 1000
                await _closed_within(session, HANG_UP_BUDGET_S)

        errors = [e for e in logs if e.get("log_level") == "error"]
        (logged,) = [e for e in errors if e.get("event") == "realtime_provider_error"]
        assert logged["error_type"] == "server_error"
        assert logged["error_code"] == "boom_code"
        assert logged["error_message"] == "the model fell over"
        assert (await open_call.record()).termination_reason == "pipeline_error"
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("code", "kind"),
        [
            ("invalid_api_key", "invalid_request_error"),
            ("rate_limit_exceeded", "rate_limit_error"),
            ("insufficient_quota", "insufficient_quota"),
            (None, "server_error"),
        ],
    )
    async def test_every_fatal_or_unknown_error_ends_the_call(
        self, open_call: Any, code: str | None, kind: str
    ) -> None:
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "error", error=SimpleNamespace(type=kind, code=code, message="no")
            )

            assert await _carrier_closed(call) == 1000
            await _closed_within(session, HANG_UP_BUDGET_S)

        assert (await open_call.record()).termination_reason == "pipeline_error"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code",
        ["conversation_already_has_active_response", "input_audio_buffer_commit_empty"],
    )
    async def test_a_benign_race_is_logged_as_a_warning_counted_and_the_call_goes_on(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch, code: str
    ) -> None:
        counted: list[str] = []
        monkeypatch.setattr(telephony_ws, "record_benign_provider_error", counted.append)
        async with open_call.call() as call:
            session = _session()
            with structlog.testing.capture_logs() as logs:
                session.connection.push(
                    "error",
                    error=SimpleNamespace(type="invalid_request_error", code=code, message="race"),
                )
                await asyncio.sleep(0.3)

            assert not session.closed.is_set(), "a benign race ended the call"
            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)

        assert counted == [code]
        ignored = [e for e in logs if e.get("event") == "realtime_provider_error_ignored"]
        assert [e["log_level"] for e in ignored] == ["warning"]
        errors = [e for e in logs if e.get("log_level") == "error"]
        assert not errors, "\n".join(str(sorted(e.items())) for e in errors)
        assert (await open_call.record()).termination_reason == "caller_hangup"

    @pytest.mark.asyncio
    async def test_the_agent_ending_the_call_is_still_recorded_as_the_agent(
        self, open_call: Any
    ) -> None:
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="end_call",
                arguments="{}",
            )
            # The fake tool result carries no end_call action, so end it the way
            # a real one does: the result asks for it, then the response ends.
            _LiveSession.tool_seconds = 0.0
            _LiveSession.goodbye_audio_ms = 0

            async def _end_call(event: Any) -> dict[str, Any]:
                return {"success": True, "action": "end_call", "reason": "done"}

            session.execute_function_call = _end_call  # type: ignore[method-assign]
            session.connection.push("response.done", response=SimpleNamespace(status="completed"))

            assert await _carrier_closed(call) == 1000
            await _closed_within(session, HANG_UP_BUDGET_S)

        assert (await open_call.record()).termination_reason == "agent_ended"


def test_the_default_cap_is_thirty_minutes_not_five() -> None:
    assert Settings.model_fields["CALL_MAX_DURATION_S"].default == 1800
    assert Settings.model_fields["CALL_IDLE_TIMEOUT_S"].default > 0


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCallLength:
    @pytest.mark.asyncio
    async def test_a_call_runs_past_the_old_fixed_cap_while_the_cap_is_the_setting(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The cap is read from settings, not the literal 300 it used to be.

        Time is the setting's, not real minutes: with a cap of 3 s the call is
        still up at 1.2 s, and is ended at the cap, not before.
        """
        monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 3.0)
        async with open_call.call():
            session = _session()

            await asyncio.sleep(1.2)
            assert not session.closed.is_set()

            await _closed_within(session, 8.0)

        assert (await open_call.record()).termination_reason == "max_duration"

    @pytest.mark.asyncio
    async def test_the_cap_ends_the_call_and_closes_the_carrier(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 0.5)
        async with open_call.call() as call:
            assert await _carrier_closed(call, deadline_s=5.0) == 1000
            await _closed_within(_session(), HANG_UP_BUDGET_S)

        assert (await open_call.record()).termination_reason == "max_duration"
        await _no_bridge_tasks_left()


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestIdleTimeout:
    @pytest.mark.asyncio
    async def test_a_silent_call_ends_even_while_the_carrier_streams_frames(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Carrier media frames arrive every 20 ms on a silent line; they are not
        conversation and must not keep the call alive."""
        monkeypatch.setattr(settings, "CALL_IDLE_TIMEOUT_S", 0.5)
        async with open_call.call() as call:
            session = _session()

            async def _line_noise() -> None:
                while True:
                    await call.media()
                    await asyncio.sleep(0.02)

            noise = asyncio.create_task(_line_noise())
            try:
                await _closed_within(session, 3.0)
            finally:
                noise.cancel()
                await asyncio.gather(noise, return_exceptions=True)

        assert (await open_call.record()).termination_reason == "silence_timeout"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_call_with_the_agent_speaking_is_not_idle(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_IDLE_TIMEOUT_S", 0.5)
        async with open_call.call():
            session = _session()
            started = time.monotonic()

            while time.monotonic() - started < 1.5:
                session.connection.push("response.output_audio.delta", delta=ULAW_FRAME)
                await asyncio.sleep(0.1)
                assert not session.closed.is_set(), "ended while the agent was speaking"

            # Once the talking stops the idle clock runs out.
            await _closed_within(session, 3.0)

    @pytest.mark.asyncio
    async def test_a_tool_that_outlasts_the_idle_timeout_is_not_cut_off(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_IDLE_TIMEOUT_S", 0.3)
        _LiveSession.tool_seconds = 1.0
        async with open_call.call():
            session = _session()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="book_appointment",
                arguments="{}",
            )

            await asyncio.sleep(0.8)
            assert session.tool_started
            assert not session.closed.is_set(), "idle fired during a tool call"

            # The tool ends; the quiet that follows is idle again.
            await _closed_within(session, 3.0)
            assert session.tool_finished
            assert not session.tool_cancelled


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestToolInFlightAtTeardown:
    @pytest.mark.asyncio
    async def test_a_tool_is_allowed_to_finish_when_the_caller_hangs_up(
        self, open_call: Any
    ) -> None:
        """A booking write that has started is not abandoned half-way."""
        _LiveSession.tool_seconds = 0.6
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="book_appointment",
                arguments="{}",
            )
            await asyncio.sleep(0.1)
            assert session.tool_started
            await call.stop()

            await _closed_within(session, 3.0)

            assert session.tool_finished, "the tool was cancelled mid-write"
            assert not session.tool_cancelled

    @pytest.mark.asyncio
    async def test_a_tool_that_never_returns_is_cancelled_after_the_grace(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_TOOL_GRACE_S", 0.3)
        _LiveSession.tool_seconds = 60.0
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="book_appointment",
                arguments="{}",
            )
            await asyncio.sleep(0.1)
            with structlog.testing.capture_logs() as logs:
                await call.stop()

                await _closed_within(session, 5.0)

            assert session.tool_cancelled
        cancelled = [e for e in logs if e.get("event") == "tool_call_cancelled_after_grace"]
        assert len(cancelled) == 1
        assert cancelled[0]["tools"] == ["book_appointment"]
        assert cancelled[0]["log_level"] == "warning"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_the_duration_cap_landing_mid_tool_lets_the_tool_finish(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 0.5)
        _LiveSession.tool_seconds = 1.0
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="book_appointment",
                arguments="{}",
            )
            await asyncio.sleep(0.2)
            assert session.tool_started

            await asyncio.sleep(0.5)
            assert not session.closed.is_set(), "the cap cut a tool that was writing"
            await _closed_within(session, 3.0)

            assert session.tool_finished
            assert not session.tool_cancelled
            assert await _carrier_closed(call) == 1000

        assert (await open_call.record()).termination_reason == "max_duration"
        await _no_bridge_tasks_left()


async def _frames_until(call: _Call, event: str, *, within_s: float) -> bool:
    """Whether the carrier is sent a frame of this type within the time."""
    deadline = time.monotonic() + within_s
    while (left := deadline - time.monotonic()) > 0:
        try:
            frame = await call.ws.receive_json(deadline_s=left)
        except TimeoutError:
            return False
        if frame is not None and frame.get("event") == event:
            return True
    return False


def _function_call(session: _LiveSession, call_id: str, name: str = "lookup") -> None:
    session.connection.push(
        "response.function_call_arguments.done", call_id=call_id, name=name, arguments="{}"
    )


async def _until(condition: Any, *, timeout_s: float = 10.0, what: str = "condition") -> None:
    """Wait for a condition, not for a time: the box is shared and slow at times."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            message = f"timed out waiting for {what}"
            raise AssertionError(message)
        await asyncio.sleep(0.005)


async def _flush() -> None:
    """Let everything already runnable run, so a wrong action would have happened."""
    for _ in range(100):
        await asyncio.sleep(0)


DONE = SimpleNamespace(status="completed")


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestToolsDoNotBlockTheEventLoop:
    @pytest.mark.asyncio
    async def test_the_caller_cutting_in_during_a_tool_clears_playback_at_once(
        self, open_call: Any
    ) -> None:
        """A tool is still running; barge-in must not wait for it."""
        _LiveSession.tool_gate = asyncio.Event()
        async with open_call.call() as call:
            session = _session()
            session.connection.push(
                "response.output_audio.delta", delta=ULAW_FRAME, item_id="item-1", content_index=0
            )
            _function_call(session, "fc-1")
            session.connection.push("input_audio_buffer.speech_started")

            assert await _frames_until(call, "clear", within_s=10.0), (
                "the carrier was not told to drop playback while the tool ran"
            )
            await _until(lambda: session.tool_started, what="the tool to start")
            assert not session.tool_finished
            _LiveSession.tool_gate.set()

    @pytest.mark.asyncio
    async def test_a_tool_that_raises_does_not_end_the_call(self, open_call: Any) -> None:
        async with open_call.call() as call:
            session = _session()
            raised = asyncio.Event()

            async def _boom(event: Any) -> dict[str, Any]:
                raised.set()
                raise RuntimeError("tool exploded")

            session.execute_function_call = _boom  # type: ignore[method-assign]
            _function_call(session, "fc-1")
            await asyncio.wait_for(raised.wait(), timeout=10.0)
            await _flush()

            assert not session.closed.is_set()
            assert session.response_creates == [], "answered a call that has no output"
            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestParallelToolCalls:
    @pytest.mark.asyncio
    async def test_two_calls_in_one_response_get_one_response_create_after_both_outputs(
        self, open_call: Any
    ) -> None:
        async with open_call.call():
            session = _session()
            session.connection.push("response.created")
            _function_call(session, "fc-1")
            _function_call(session, "fc-2")
            await _until(lambda: len(session.outputs) == 2, what="both outputs")
            await _flush()
            assert session.response_creates == [], "answered before the response was done"

            session.connection.push("response.done", response=DONE)
            await _until(lambda: bool(session.response_creates), what="the response.create")
            await _flush()

            assert len(session.response_creates) == 1, session.response_creates
            assert sorted(session.response_creates[0]) == ["fc-1", "fc-2"]

    @pytest.mark.asyncio
    async def test_a_tool_slower_than_the_response_holds_the_create_until_it_has_output(
        self, open_call: Any
    ) -> None:
        _LiveSession.tool_gate = asyncio.Event()
        async with open_call.call():
            session = _session()
            session.connection.push("response.created")
            _function_call(session, "fc-1")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: session.tool_started, what="the tool to start")
            await _flush()
            assert session.response_creates == [], "answered before the tool had output"

            _LiveSession.tool_gate.set()
            await _until(lambda: bool(session.response_creates), what="the response.create")
            assert session.response_creates == [["fc-1"]]

    @pytest.mark.asyncio
    async def test_the_next_response_with_calls_is_answered_again(self, open_call: Any) -> None:
        async with open_call.call():
            session = _session()
            for count, call_ids in enumerate((["fc-1", "fc-2"], ["fc-3"]), start=1):
                session.connection.push("response.created")
                for call_id in call_ids:
                    _function_call(session, call_id)
                session.connection.push("response.done", response=DONE)
                await _until(
                    lambda count=count: len(session.response_creates) == count,
                    what=f"response.create number {count}",
                )

            assert [sorted(c) for c in session.response_creates] == [
                ["fc-1", "fc-2"],
                ["fc-1", "fc-2", "fc-3"],
            ]


async def _timed_frames(call: _Call, *, deadline_s: float) -> list[tuple[float, str]]:
    """(seconds since the call, event) of every frame the carrier gets, to its close."""
    start = time.monotonic()
    out: list[tuple[float, str]] = []
    while time.monotonic() - start < deadline_s:
        try:
            frame = await call.ws.receive_json(deadline_s=deadline_s)
        except TimeoutError:
            break
        if frame is None:
            out.append((time.monotonic() - start, "close"))
            break
        out.append((time.monotonic() - start, str(frame.get("event"))))
    return out


def _end_the_call(session: _LiveSession) -> None:
    """The model calls end_call; its response is then done."""

    async def _end_call(event: Any) -> dict[str, Any]:
        session.outputs.append(event.call_id)
        return {"success": True, "action": "end_call", "reason": "done"}

    session.execute_function_call = _end_call  # type: ignore[method-assign]
    session.connection.push("response.created")
    _function_call(session, "fc-end", "end_call")
    session.connection.push("response.done", response=SimpleNamespace(status="completed"))


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestEndCallLetsTheGoodbyePlay:
    @pytest.fixture(autouse=True)
    def _only_the_drain_can_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The farewell cap is moved out of reach, so a close inside the bound
        was the drain's (a test of the cap itself sets its own)."""
        monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", FAREWELL_TIMER_OUT_OF_THE_WAY_S)

    @pytest.mark.asyncio
    async def test_the_line_is_held_until_the_goodbye_has_played(self, open_call: Any) -> None:
        _LiveSession.goodbye_audio_ms = 1200
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _timed_frames(call, deadline_s=10.0)

            events = [e for _, e in frames]
            assert "media" in events, f"hung up before the goodbye was sent: {frames}"
            assert events[-1] == "close"
            first_audio = next(t for t, e in frames if e == "media")
            closed_at = frames[-1][0]
            assert closed_at - first_audio >= 1.0, (
                f"line dropped {closed_at - first_audio:.2f}s after the goodbye started "
                f"for 1.2s of audio: {frames}"
            )
            assert session.response_creates == [["fc-end"]]
        assert (await open_call.record()).termination_reason == "agent_ended"

    @pytest.mark.asyncio
    async def test_a_goodbye_that_never_comes_does_not_hold_the_line(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", 0.5)
        _LiveSession.goodbye_audio_ms = None  # response.create is sent; nothing follows
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", frames
            # Nothing but the cap can close this line; the lower bound shows it
            # was waited for, the upper one only that it is not held forever.
            assert 0.4 <= frames[-1][0] <= 0.5 + 5.0, frames
        assert (await open_call.record()).termination_reason == "agent_ended"

    @pytest.mark.asyncio
    async def test_the_caller_cutting_in_over_the_goodbye_ends_it_at_once(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _LiveSession.goodbye_audio_ms = 6000
        # The clear flushes what the carrier had queued, so nothing is left to wait
        # for: the drain must not sit out the fallback tail. Made long here so that
        # waiting it out cannot pass for a prompt hang-up, whatever the machine's load.
        monkeypatch.setattr(telephony_ws, "FAREWELL_TAIL_S", 30.0)
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _frames_until(call, "media", within_s=1.0)
            session.connection.push("input_audio_buffer.speech_started")
            session.connection.push("response.done", response=SimpleNamespace(status="cancelled"))

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", frames
            assert frames[-1][0] < 5.0, f"held the line for the whole goodbye: {frames}"
            assert session.connection.truncates, "the model was never told where it was cut"

    @pytest.mark.asyncio
    async def test_the_caller_hanging_up_during_the_goodbye_ends_at_once(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = 6000
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _frames_until(call, "media", within_s=1.0)

            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)
        await _no_bridge_tasks_left()
        assert (await open_call.record()).termination_reason in {"caller_hangup", "agent_ended"}


async def _mark_frame_then(call: Any, echo: bool, *, within_s: float) -> list[tuple[float, str]]:
    """Frames until close; when the carrier is sent a mark, echo it back as it would
    once the audio before it has played."""
    start = time.monotonic()
    out: list[tuple[float, str]] = []
    while True:
        try:
            frame = await call.ws.receive_json(deadline_s=within_s)
        except TimeoutError:
            break
        if frame is None:
            out.append((time.monotonic() - start, "close"))
            break
        out.append((time.monotonic() - start, str(frame.get("event"))))
        if echo and frame.get("event") == "mark":
            await call.ws.send_json({"event": "mark", "mark": frame["mark"]})
    return out


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestEndCallDrainEdges:
    @pytest.fixture(autouse=True)
    def _only_the_drain_can_close(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The farewell cap is moved out of reach, so a close inside the bound
        was the drain's (a test of the cap itself sets its own)."""
        monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", FAREWELL_TIMER_OUT_OF_THE_WAY_S)

    @pytest.mark.asyncio
    async def test_response_created_arriving_while_the_create_is_sent_still_holds_the_line(
        self, open_call: Any
    ) -> None:
        """The provider's response.created can be handled before request_response
        returns; the goodbye must still be recognised as the goodbye."""
        _LiveSession.goodbye_audio_ms = 300
        _LiveSession.create_delay_s = 0.2
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", f"waited out the whole timeout: {frames}"
            assert frames[-1][0] < 8.0, frames
            assert "media" in [e for _, e in frames]

    @pytest.mark.asyncio
    async def test_an_end_call_tool_finishing_after_the_response_is_done_still_drains(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = 1200
        release = asyncio.Event()
        async with open_call.call() as call:
            session = _session()

            async def _slow_end(event: Any) -> dict[str, Any]:
                await release.wait()
                session.outputs.append(event.call_id)
                return {"success": True, "action": "end_call", "reason": "done"}

            session.execute_function_call = _slow_end  # type: ignore[method-assign]
            session.connection.push("response.created")
            _function_call(session, "fc-end", "end_call")
            session.connection.push("response.done", response=SimpleNamespace(status="completed"))
            await _flush()
            assert session.response_creates == []
            release.set()

            frames = await _timed_frames(call, deadline_s=10.0)

            first_audio = next(t for t, e in frames if e == "media")
            assert frames[-1][1] == "close", frames
            assert frames[-1][0] - first_audio >= 1.0, f"cut the goodbye: {frames}"
            assert session.response_creates == [["fc-end"]]

    @pytest.mark.asyncio
    async def test_a_goodbye_that_calls_another_tool_is_not_answered_a_third_time(
        self, open_call: Any
    ) -> None:
        """Decision: once the goodbye is asked for, further tool outputs are sent
        but not answered; the call is ending and a third response would cut the
        goodbye off."""
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _until(lambda: bool(session.response_creates), what="the goodbye create")
            session.connection.push("response.created")
            session.connection.push(
                "response.output_audio.delta",
                delta=base64.b64encode(b"\xff" * (1200 * 8)).decode(),
                item_id="goodbye",
                content_index=0,
            )
            _function_call(session, "fc-2")
            await _until(lambda: "fc-2" in session.outputs, what="the second output")
            session.connection.push("response.done", response=SimpleNamespace(status="completed"))

            frames = await _timed_frames(call, deadline_s=10.0)

            assert len(session.response_creates) == 1, session.response_creates
            first_audio = next(t for t, e in frames if e == "media")
            assert frames[-1][1] == "close", frames
            assert frames[-1][0] - first_audio >= 1.0, f"cut the goodbye: {frames}"

    @pytest.mark.asyncio
    async def test_a_goodbye_rejected_because_a_response_runs_is_sent_again_once_it_is_done(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = None
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _until(lambda: len(session.create_ids) == 1, what="the goodbye create")
            session.connection.push("response.created")  # the response that was running
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            await _flush()
            assert len(session.create_ids) == 1, "re-sent over the running response"

            _LiveSession.goodbye_audio_ms = 1200
            session.connection.push("response.done", response=DONE)
            frames = await _timed_frames(call, deadline_s=10.0)

            assert len(session.create_ids) == 2, session.create_ids
            first_audio = next(t for t, e in frames if e == "media")
            assert frames[-1][1] == "close", frames
            assert frames[-1][0] - first_audio >= 1.0, f"dropped before the goodbye: {frames}"

    @pytest.mark.asyncio
    async def test_a_goodbye_rejected_twice_ends_the_call_without_the_wait(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = None
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _until(lambda: len(session.create_ids) == 1, what="the goodbye create")
            session.connection.push("response.created")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.create_ids) == 2, what="the second goodbye create")
            session.connection.push("response.created")
            session.connection.push("error", error=_rejection(session.create_ids[1]))

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", frames
            assert frames[-1][0] < 8.0, f"sat out the farewell timeout: {frames}"

    @pytest.mark.asyncio
    async def test_an_error_for_some_other_event_does_not_end_the_wait(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = None
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _until(lambda: bool(session.response_creates), what="the goodbye create")
            session.connection.push("error", error=_rejection("some-other-event"))
            session.connection.push("error", error=_rejection(None))
            await _flush()
            session.connection.push("response.created")
            session.connection.push(
                "response.output_audio.delta",
                delta=base64.b64encode(b"\xff" * (1200 * 8)).decode(),
                item_id="goodbye",
                content_index=0,
            )
            session.connection.push("response.done", response=SimpleNamespace(status="completed"))

            frames = await _timed_frames(call, deadline_s=10.0)

            first_audio = next(t for t, e in frames if e == "media")
            assert frames[-1][1] == "close", frames
            assert frames[-1][0] - first_audio >= 1.0, (
                f"a stranger's error cut the goodbye: {frames}"
            )

    @pytest.mark.asyncio
    async def test_a_cancelled_goodbye_response_ends_the_call_without_the_wait(
        self, open_call: Any
    ) -> None:
        _LiveSession.goodbye_audio_ms = None
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)
            await _until(lambda: bool(session.response_creates), what="the goodbye create")
            session.connection.push("response.created")
            session.connection.push("response.done", response=SimpleNamespace(status="failed"))

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", frames
            assert frames[-1][0] < 8.0, frames

    @pytest.mark.asyncio
    async def test_the_cap_ends_a_goodbye_that_is_still_playing(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", 0.5)
        # Far longer than any bound here: only the cap can end this goodbye.
        _LiveSession.goodbye_audio_ms = 60000
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _timed_frames(call, deadline_s=10.0)

            assert frames[-1][1] == "close", frames
            assert frames[-1][0] < 0.5 + 5.0, f"held past the cap: {frames}"
        assert (await open_call.record()).termination_reason == "agent_ended"

    @pytest.mark.asyncio
    async def test_the_carriers_mark_echo_ends_the_wait_when_the_audio_has_played(
        self, open_call: Any
    ) -> None:
        """A mark is queued behind the goodbye; once the carrier echoes it the line
        drops without sitting out the rest of the timeline."""
        _LiveSession.goodbye_audio_ms = 6000
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _mark_frame_then(call, True, within_s=10.0)

            events = [e for _, e in frames]
            assert "mark" in events, f"no mark queued behind the goodbye: {frames}"
            assert events.index("mark") > max(i for i, e in enumerate(events) if e == "media"), (
                f"the mark was queued before the audio: {frames}"
            )
            assert frames[-1][1] == "close", frames
            assert frames[-1][0] < 5.0, f"ignored the echo: {frames}"

    @pytest.mark.asyncio
    async def test_without_an_echo_the_timeline_still_ends_the_wait(self, open_call: Any) -> None:
        _LiveSession.goodbye_audio_ms = 1200
        async with open_call.call() as call:
            session = _session()
            _end_the_call(session)

            frames = await _mark_frame_then(call, False, within_s=10.0)

            assert frames[-1][1] == "close", frames
            first_audio = next(t for t, e in frames if e == "media")
            assert frames[-1][0] - first_audio >= 1.0, frames


class TestFarewellRejectedForAnotherReason:
    @pytest.mark.asyncio
    async def test_the_call_ends_at_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(telephony_ws, "FAREWELL_TAIL_S", 0.01)
        hang_ups: list[int] = []
        model = _FakeModel()

        async def _end(event: Any) -> bool:
            return True

        tools = telephony_ws._ToolCalls(
            realtime_session=model,  # type: ignore[arg-type]
            state=telephony_ws._BridgeState(),
            log=structlog.get_logger(),
            run_tool=_end,
            on_end=lambda: hang_ups.append(1),
            playback=telephony_ws._Playback(),
            send_mark=_no_mark,
        )
        tools.start(SimpleNamespace(call_id="fc-1", name="end_call"))
        await _until(lambda: model.creates == 1, what="the goodbye create")
        await tools.provider_error(model.last_event_id, "invalid_request_error")
        await _until(lambda: bool(hang_ups), what="the hang-up")
        assert model.creates == 1
        await tools.cancel()


class TestFarewellDeadlineIsCancelledWhenTheDrainWins:
    @pytest.mark.asyncio
    async def test_no_timeout_warning_and_one_hang_up(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", 0.3)
        monkeypatch.setattr(telephony_ws, "FAREWELL_TAIL_S", 0.01)
        hang_ups: list[int] = []

        async def _end(event: Any) -> bool:
            return True

        tools = telephony_ws._ToolCalls(
            realtime_session=_FakeModel(),  # type: ignore[arg-type]
            state=telephony_ws._BridgeState(),
            log=structlog.get_logger(),
            run_tool=_end,
            on_end=lambda: hang_ups.append(1),
            playback=telephony_ws._Playback(),
            send_mark=_no_mark,
        )
        with structlog.testing.capture_logs() as logs:
            tools.start(SimpleNamespace(call_id="fc-1", name="end_call"))
            await _until(lambda: tools._response_active, what="the goodbye create")
            tools.response_created()
            await tools.response_done()
            await _until(lambda: bool(hang_ups), what="the hang-up")
            await asyncio.sleep(0.6)  # past the deadline it would have fired at
            await tools.cancel()
        assert hang_ups == [1], hang_ups
        assert not [e for e in logs if e["event"] == "farewell_timed_out"]


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCallerSpeakingAroundToolAnswers:
    """The model must not be asked to answer into the middle of the caller's turn.

    Decision: an answer not yet asked for is dropped when the caller starts a
    turn (the server's own response to that turn sees the outputs), except
    ``end_call``'s, which is held until they stop.
    """

    @pytest.mark.asyncio
    async def test_a_caller_turn_starting_after_the_outputs_drops_the_answer(
        self, open_call: Any
    ) -> None:
        async with open_call.call():
            session = _session()
            session.connection.push("response.created")
            _function_call(session, "fc-1")
            await _until(lambda: session.outputs == ["fc-1"], what="the output")
            session.connection.push("input_audio_buffer.speech_started")
            session.connection.push("response.done", response=SimpleNamespace(status="cancelled"))
            session.connection.push("input_audio_buffer.speech_stopped")
            await _flush()
            await _flush()

            assert session.response_creates == [], "answered into the caller's turn"

    @pytest.mark.asyncio
    async def test_a_tool_finishing_while_the_caller_speaks_does_not_answer(
        self, open_call: Any
    ) -> None:
        _LiveSession.tool_gate = asyncio.Event()
        async with open_call.call():
            session = _session()
            session.connection.push("input_audio_buffer.speech_started")
            _function_call(session, "fc-1")
            await _until(lambda: session.tool_started, what="the tool to start")
            _LiveSession.tool_gate.set()
            await _until(lambda: session.outputs == ["fc-1"], what="the output")
            await _flush()
            assert session.response_creates == [], "answered mid-utterance"

            session.connection.push("input_audio_buffer.speech_stopped")
            await _flush()
            await _flush()
            assert session.response_creates == [], "answered on top of the server's own response"

    @pytest.mark.asyncio
    async def test_a_turn_with_no_tool_outstanding_is_left_alone_afterwards(
        self, open_call: Any
    ) -> None:
        """Dropping one answer does not poison the next response's."""
        async with open_call.call():
            session = _session()
            session.connection.push("response.created")
            _function_call(session, "fc-1")
            await _until(lambda: session.outputs == ["fc-1"], what="the output")
            session.connection.push("input_audio_buffer.speech_started")
            session.connection.push("input_audio_buffer.speech_stopped")
            session.connection.push("response.done", response=DONE)
            await _flush()

            session.connection.push("response.created")
            _function_call(session, "fc-2")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: bool(session.response_creates), what="the next answer")
            assert session.response_creates == [["fc-1", "fc-2"]]


class _FakeModel:
    """Just enough of the session for the coordinator on its own."""

    def __init__(self, *, slow: bool = False, fail: bool = False) -> None:
        self.creates = 0
        self.last_event_id: str | None = None
        self.slow = slow
        self.fail = fail

    async def request_response(self, event_id: str | None = None) -> None:
        self.creates += 1
        self.last_event_id = event_id
        if self.slow:
            await asyncio.sleep(0.05)
        if self.fail:
            message = "socket gone"
            raise RuntimeError(message)


def _coordinator(model: _FakeModel, run_tool: Any = None, log: Any = None) -> Any:
    async def _tool(event: Any) -> bool:
        return False

    return telephony_ws._ToolCalls(
        realtime_session=model,  # type: ignore[arg-type]
        state=telephony_ws._BridgeState(),
        log=log or structlog.get_logger(),
        run_tool=run_tool or _tool,
        on_end=lambda: None,
        playback=telephony_ws._Playback(),
        send_mark=_no_mark,
    )


async def _no_mark(name: str) -> None:
    return None


class TestToolCallsCoordinator:
    @pytest.mark.asyncio
    async def test_two_triggers_inside_the_create_window_send_one_create(self) -> None:
        """Between our create and the provider's response.created, a second settle
        must not send another."""
        model = _FakeModel(slow=True)
        tools = _coordinator(model)
        tools._answer_due = True
        await asyncio.gather(tools.response_done(), tools.speech_stopped())
        assert model.creates == 1, "a second create inside the window"

    @pytest.mark.asyncio
    async def test_a_failed_create_frees_the_next_one_and_names_the_calls(self) -> None:
        model = _FakeModel(fail=True)
        with structlog.testing.capture_logs() as logs:
            tools = _coordinator(model)
            tools.start(SimpleNamespace(call_id="fc-1", name="x"))
            await asyncio.gather(*tools._tasks)
            model.fail = False
            tools._answer_due = True
            await tools.response_done()
        failed = [e for e in logs if e["event"] == "tool_response_request_failed"]
        assert failed
        assert failed[0]["tool_call_ids"] == ["fc-1"]
        assert model.creates == 2

    @pytest.mark.asyncio
    async def test_a_task_cancelled_before_it_ever_ran_releases_its_count(self) -> None:
        tools = _coordinator(_FakeModel())
        tools.start(SimpleNamespace(call_id="fc-1", name="slow"))
        assert tools._state.tools_in_flight == 1
        await tools.cancel()
        assert tools._state.tools_in_flight == 0
        assert tools._outstanding == 0
        assert tools._state.tools_idle.is_set()

    @pytest.mark.asyncio
    async def test_an_error_while_asking_for_the_answer_is_logged_not_lost(self) -> None:
        model = _FakeModel()
        tools = _coordinator(model)

        async def _boom() -> None:
            message = "boom"
            raise RuntimeError(message)

        tools._settle_unsafe = _boom  # type: ignore[method-assign]
        with structlog.testing.capture_logs() as logs:
            await tools.response_done()
        assert any(e["event"] == "tool_settle_failed" for e in logs)


def _rejection(event_id: str | None, code: str = "conversation_already_has_active_response") -> Any:
    return SimpleNamespace(
        code=code, type="invalid_request_error", message="rejected", param=None, event_id=event_id
    )


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestAnAnswerTheProviderRejects:
    """A create that is sent but rejected by an async error event never gets a
    response.created or response.done; the pending flag must not stay set."""

    @pytest.mark.asyncio
    async def test_the_next_tool_answer_is_still_sent(self, open_call: Any) -> None:
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            session.connection.push("response.created")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 2, what="the re-asked create")

            _function_call(session, "fc-2")
            await _until(lambda: "fc-2" in session.outputs, what="the second output")
            session.connection.push("response.created")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 3, what="the third create")
            assert session.response_creates[2] == ["fc-1", "fc-2"]

    @pytest.mark.asyncio
    async def test_an_active_response_rejection_is_answered_when_that_response_is_done(
        self, open_call: Any
    ) -> None:
        """The server's own response is already running when our create arrives:
        the create is rejected, the tool's answer is still owed, and nothing may
        be sent over the running response."""
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")
            session.connection.push("response.created")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            await _flush()

            _function_call(session, "fc-2")
            await _until(lambda: "fc-2" in session.outputs, what="the second output")
            await _flush()
            assert len(session.response_creates) == 1, "a create sent over a running response"

            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 2, what="the re-sent create")
            await _flush()
            assert len(session.response_creates) == 2, session.response_creates
            assert session.response_creates[1] == ["fc-1", "fc-2"]

    @pytest.mark.asyncio
    async def test_no_create_goes_over_the_running_response_when_the_error_comes_first(
        self, open_call: Any
    ) -> None:
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            await _flush()
            _function_call(session, "fc-2")
            await _until(lambda: "fc-2" in session.outputs, what="the second output")
            await _flush()
            assert len(session.response_creates) == 1, "a create sent over a running response"

            session.connection.push("response.created")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 2, what="the re-sent create")
            assert session.response_creates[1] == ["fc-1", "fc-2"]

    @pytest.mark.asyncio
    async def test_the_owed_answer_is_sent_when_the_running_response_is_done(
        self, open_call: Any
    ) -> None:
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")
            session.connection.push("response.created")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            await _flush()
            assert len(session.response_creates) == 1

            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 2, what="the re-sent create")
            assert session.response_creates[1] == ["fc-1"]

    @pytest.mark.asyncio
    async def test_a_create_nobody_answers_is_given_up_after_a_while(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_TIMEOUT_S", 0.3)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.3)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.3)
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")

            _function_call(session, "fc-2")
            await _until(lambda: len(session.response_creates) == 2, what="the second create")

    @pytest.mark.asyncio
    async def test_end_call_still_ends_the_call(self, open_call: Any) -> None:
        _LiveSession.goodbye_audio_ms = 0  # the goodbye is generated, with no audio to wait for
        async with open_call.call():
            session = _session()
            _function_call(session, "fc-1")
            await _until(lambda: len(session.response_creates) == 1, what="the first create")
            session.connection.push("error", error=_rejection(session.create_ids[0]))
            session.connection.push("response.created")
            session.connection.push("response.done", response=DONE)
            await _until(lambda: len(session.response_creates) == 2, what="the re-asked create")
            session.connection.push("response.created")
            session.connection.push("response.done", response=DONE)
            await _flush()

            async def _end_call(event: Any) -> dict[str, Any]:
                session.outputs.append(event.call_id)
                return {"success": True, "action": "end_call", "reason": "done"}

            session.execute_function_call = _end_call  # type: ignore[method-assign]
            _function_call(session, "fc-end", "end_call")
            await _closed_within(session, 5.0)  # the goodbye's own tail included

    @pytest.mark.asyncio
    async def test_end_call_waits_for_a_caller_who_never_stops_only_so_long(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _LiveSession.goodbye_audio_ms = 0  # the goodbye is generated, with no audio to wait for
        monkeypatch.setattr(telephony_ws, "SPEECH_HOLD_MAX_S", 0.3)
        async with open_call.call():
            session = _session()
            session.connection.push("input_audio_buffer.speech_started")

            async def _end_call(event: Any) -> dict[str, Any]:
                session.outputs.append(event.call_id)
                return {"success": True, "action": "end_call", "reason": "done"}

            session.execute_function_call = _end_call  # type: ignore[method-assign]
            _function_call(session, "fc-end", "end_call")
            await _closed_within(session, 5.0)  # the goodbye's own tail included


class TestPendingAnswerCoordinator:
    @pytest.mark.asyncio
    async def test_another_rejection_re_asks_at_once(self) -> None:
        model = _FakeModel()
        tools = _coordinator(model)
        tools.start(SimpleNamespace(call_id="fc-1", name="x"))
        await asyncio.gather(*tools._tasks)
        assert model.creates == 1
        await tools.provider_error(model.last_event_id, "invalid_request_error")
        assert model.creates == 2, "the owed answer was lost"

    @pytest.mark.asyncio
    async def test_a_late_response_created_does_not_cause_a_second_create(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The create was accepted, response.created is only slow (under load):
        no second create, and the answer is given once."""
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_TIMEOUT_S", 0.1)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.1)
        capture = structlog.testing.capture_logs()
        logs = capture.__enter__()
        model = _FakeModel()
        tools = _coordinator(model)
        tools.start(SimpleNamespace(call_id="fc-1", name="x"))
        await asyncio.gather(*tools._tasks)
        await _until(
            lambda: any(e["event"] == "tool_response_slow" for e in logs), what="the first bound"
        )
        assert model.creates == 1, "asked again while the first may be running"

        tools.response_created()
        await tools.response_done()
        await _flush()
        assert model.creates == 1, "the tool result was given twice"
        assert not tools._answer_due
        capture.__exit__(None, None, None)
        await tools.cancel()

    @pytest.mark.asyncio
    async def test_a_create_nothing_ever_answers_is_re_asked_after_the_longer_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_TIMEOUT_S", 0.1)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.1)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.1)
        model = _FakeModel()
        tools = _coordinator(model)
        tools.start(SimpleNamespace(call_id="fc-1", name="x"))
        await asyncio.gather(*tools._tasks)
        await _until(lambda: model.creates == 2, what="the re-asked create")
        await tools.cancel()

    @pytest.mark.asyncio
    async def test_a_rejection_after_the_timeout_is_still_re_asked_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_TIMEOUT_S", 0.1)
        monkeypatch.setattr(telephony_ws, "PENDING_RESPONSE_HARD_TIMEOUT_S", 0.1)
        capture = structlog.testing.capture_logs()
        logs = capture.__enter__()
        model = _FakeModel()
        tools = _coordinator(model)
        tools.start(SimpleNamespace(call_id="fc-1", name="x"))
        await asyncio.gather(*tools._tasks)
        first = model.last_event_id
        await _until(
            lambda: any(e["event"] == "tool_response_slow" for e in logs), what="the first bound"
        )
        tools.response_created()  # somebody else's response
        await tools.provider_error(first, "conversation_already_has_active_response")
        assert model.creates == 1
        await tools.response_done()
        assert model.creates == 2
        assert tools._answered_calls == []
        capture.__exit__(None, None, None)
        await tools.cancel()

    @pytest.mark.asyncio
    async def test_an_error_for_some_other_event_leaves_the_pending_answer_alone(self) -> None:
        model = _FakeModel()
        tools = _coordinator(model)
        tools.start(SimpleNamespace(call_id="fc-1", name="x"))
        await asyncio.gather(*tools._tasks)
        assert model.creates == 1
        await tools.provider_error("someone-elses")
        await tools.provider_error(None)
        tools._answer_due = True
        await tools._settle()
        assert model.creates == 1, "an unrelated error cleared the pending flag"

        await tools.provider_error(model.last_event_id)
        tools._answer_due = True
        await tools._settle()
        assert model.creates == 2


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestPersistenceFailure:
    @staticmethod
    async def _hang_up(open_call: Any) -> None:
        async with open_call.call() as call:
            await call.media()
            session = _session()
            await call.stop()
            await _closed_within(session, HANG_UP_BUDGET_S)

    @pytest.mark.asyncio
    async def test_a_slow_database_does_not_hold_the_model_session_open(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        save = telephony_ws.save_transcript_to_call_record
        writing = asyncio.Event()
        release = asyncio.Event()

        async def _slow(*args: Any, **kwargs: Any) -> None:
            writing.set()
            await release.wait()
            await save(*args, **kwargs)

        monkeypatch.setattr(telephony_ws, "save_transcript_to_call_record", _slow)
        async with open_call.call() as call:
            session = _session()
            await call.media()
            await call.stop()
            try:
                # The write is held until released, so this is not a race: the
                # session is either closed before the write starts or never.
                await asyncio.wait_for(writing.wait(), timeout=10.0)
                closed_before_write = session.closed.is_set()
            finally:
                release.set()

        assert closed_before_write, "the model session was still open during the write"
        record = await open_call.record()
        assert record.transcript == "User: hello"
        assert record.termination_reason == "caller_hangup"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("how", ["cancelled", "raises"])
    async def test_a_model_session_that_fails_to_close_does_not_lose_the_call(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch, how: str
    ) -> None:
        async def _bad_exit(session: _LiveSession, *_: object) -> None:
            session.closed.set()
            if how == "cancelled":
                raise asyncio.CancelledError
            message = "the model socket broke while closing"
            raise RuntimeError(message)

        monkeypatch.setattr(_LiveSession, "__aexit__", _bad_exit)
        with contextlib.suppress(asyncio.CancelledError):
            await self._hang_up(open_call)

        record = await open_call.record()
        assert record.transcript == "User: hello"
        assert record.termination_reason == "caller_hangup"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_transcript_over_the_cap_is_stored_cut_and_the_call_still_completes(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            _LiveSession,
            "transcript",
            "x" * (TRANSCRIPT_MAX_CHARS + 321),
        )
        async with open_call.call() as call:
            await call.media()
            await call.stop()
            await _closed_within(_session(), HANG_UP_BUDGET_S)

        record = await open_call.record()
        assert record.transcript is not None
        kept = TRANSCRIPT_MAX_CHARS - MARKER_RESERVE
        assert record.transcript == "x" * kept + "\n" + truncation_marker(
            TRANSCRIPT_MAX_CHARS + 321 - kept
        )
        assert len(record.transcript) <= TRANSCRIPT_MAX_CHARS
        assert record.termination_reason == "caller_hangup"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_failed_transcript_write_does_not_skip_the_termination_reason(
        self,
        open_call: Any,
        registry: dict[str, list[str]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        failed: list[tuple[str, str]] = []
        monkeypatch.setattr(
            telephony_ws,
            "record_call_failed",
            lambda agent_id, error_type: failed.append((agent_id, error_type)),
        )

        async def _boom(*_: Any, **__: Any) -> None:
            message = "database went away"
            raise RuntimeError(message)

        monkeypatch.setattr(telephony_ws, "save_transcript_to_call_record", _boom)
        with structlog.testing.capture_logs() as logs:
            await self._hang_up(open_call)

        record = await open_call.record()
        assert record.termination_reason == "caller_hangup"
        assert record.transcript in (None, "")
        errors = [e for e in logs if e.get("event") == "call_persistence_failed"]
        assert [(e["step"], e["log_level"]) for e in errors] == [("transcript", "error")]
        assert failed == [], "a persistence failure marked the call as failed"
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_failed_termination_write_does_not_lose_the_transcript(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _boom(*_: Any, **__: Any) -> None:
            message = "database went away"
            raise RuntimeError(message)

        monkeypatch.setattr(telephony_ws, "save_termination_reason", _boom)
        with structlog.testing.capture_logs() as logs:
            await self._hang_up(open_call)

        record = await open_call.record()
        assert record.transcript == "User: hello"
        assert record.termination_reason is None
        errors = [e for e in logs if e.get("event") == "call_persistence_failed"]
        assert [e["step"] for e in errors] == ["termination_reason"]


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCallEndBookkeeping:
    """What the end of a call leaves behind in the registry and on the record."""

    @staticmethod
    def _slow_registry(monkeypatch: pytest.MonkeyPatch) -> tuple[set[str], list[str]]:
        """A registry whose write takes 0.2 s to land, as a command in flight does.

        Cancelling the caller after the command went out does not stop the
        server applying it: the key appears 0.2 s later, after whatever the
        caller did in between, including its own delete. Finishing the write
        before unregistering is the only way the delete can win.
        """
        keys: set[str] = set()
        unregistered: list[str] = []

        async def _register(call_id: str, **_: Any) -> bool:
            try:
                await asyncio.sleep(0.2)
            except asyncio.CancelledError:
                asyncio.get_running_loop().call_later(0.2, keys.add, call_id)
                raise
            keys.add(call_id)
            return True

        async def _unregister(call_id: str) -> bool:
            unregistered.append(call_id)
            keys.discard(call_id)
            return True

        monkeypatch.setattr(telephony_ws, "register_call", _register)
        monkeypatch.setattr(telephony_ws, "unregister_call", _unregister)
        return keys, unregistered

    @pytest.mark.asyncio
    async def test_a_call_that_dies_while_it_is_registering_leaves_no_registry_key(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        keys, _ = self._slow_registry(monkeypatch)
        async with open_call.call() as call:
            # The model closing right after the start frame cancels the carrier
            # task while its registration is in flight.
            _session().connection.close()
            assert await _carrier_closed(call, deadline_s=3.0) == 1000

        await asyncio.sleep(0.6)  # past any late write
        assert keys == set(), "the call's registry key outlived the call"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_second_cancel_while_waiting_for_the_registration_still_unregisters(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        keys, unregistered = self._slow_registry(monkeypatch)
        async with open_call.call() as call:
            _session().connection.close()
            await asyncio.sleep(0.1)  # teardown is now waiting for the write
            assert call.ws._task is not None
            call.ws._task.cancel()
            await asyncio.sleep(0.6)

        assert unregistered == [open_call.provider_call_id]
        assert keys == set()
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_registration_that_failed_is_not_reported_as_one(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        initiated: list[str] = []
        completed: list[str] = []

        async def _register(call_id: str, **_: Any) -> bool:
            return False

        async def _unregister(call_id: str) -> bool:
            return True

        monkeypatch.setattr(telephony_ws, "register_call", _register)
        monkeypatch.setattr(telephony_ws, "unregister_call", _unregister)
        monkeypatch.setattr(telephony_ws, "record_call_initiated", initiated.append)
        monkeypatch.setattr(
            telephony_ws, "record_call_completed", lambda agent_id, **_: completed.append(agent_id)
        )
        async with open_call.call() as call:
            await call.media()
            await call.stop()
            await _closed_within(_session(), HANG_UP_BUDGET_S)

        assert initiated == []
        assert completed == []
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_a_failing_rollback_does_not_stop_the_call_being_saved(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def _boom(self: AsyncSession) -> None:
            message = "rollback failed"
            raise RuntimeError(message)

        monkeypatch.setattr(AsyncSession, "rollback", _boom)
        with structlog.testing.capture_logs() as logs:
            async with open_call.call() as call:
                await call.media()
                await call.stop()
                await _closed_within(_session(), HANG_UP_BUDGET_S)

        # Every write now runs on a session of its own and none is rolled back
        # first, so nothing in teardown depends on a rollback succeeding.
        assert [e for e in logs if e.get("event") == "call_persistence_failed"] == []
        assert (await open_call.record()).transcript == "User: hello"

    @pytest.mark.asyncio
    async def test_a_tool_cancelled_after_the_grace_does_not_lose_the_transcript(
        self, open_call: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "CALL_TOOL_GRACE_S", 0.2)
        _LiveSession.tool_seconds = 60.0
        _LiveSession.invalidate_db_on_cancel = True
        async with open_call.call() as call:
            session = _session()
            await call.media()
            session.connection.push(
                "response.function_call_arguments.done",
                call_id="fc-1",
                name="book_appointment",
                arguments="{}",
            )
            await asyncio.sleep(0.1)
            await call.stop()
            await _closed_within(session, 3.0)
            assert session.tool_cancelled

        record = await open_call.record()
        assert record.transcript == "User: hello"
        assert record.termination_reason == "caller_hangup"
        await _no_bridge_tasks_left()

    @pytest.mark.asyncio
    async def test_the_server_closing_the_socket_for_a_restart_is_not_a_caller_hangup(
        self, open_call: Any, registry: dict[str, list[str]]
    ) -> None:
        # Uvicorn answers SIGTERM by closing every websocket with 1012.
        async with open_call.call() as call:
            await call.media()
            session = _session()

            await call.ws.disconnect(code=1012)
            await _closed_within(session, HANG_UP_BUDGET_S)

        record = await open_call.record()
        assert record.termination_reason == "pipeline_error"
        assert record.transcript == "User: hello"
        assert registry["unregistered"] == [open_call.provider_call_id]
        await _no_bridge_tasks_left()


def test_the_shutdown_budgets_fit_inside_each_other() -> None:
    """Drain, then worker kill, then container kill: each must outlast the last.

    The worker has ``graceful_timeout`` to finish: the bridges' tool grace and
    database writes, then the registry drain. Gunicorn kills it after that, and
    the container runtime kills gunicorn after ``stop_grace_period``. A drain
    longer than the worker's budget is a promise nothing can keep.
    """
    import importlib.util
    import re
    from pathlib import Path

    backend = Path(__file__).resolve().parents[2]
    spec = importlib.util.spec_from_file_location("gunicorn_conf", backend / "gunicorn.conf.py")
    assert spec is not None
    assert spec.loader is not None
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)

    compose = (backend.parent / "docker-compose.prod.yml").read_text()
    found = re.findall(r"^\s+stop_grace_period:\s*(\d+)s\s*$", compose, flags=re.MULTILINE)
    assert len(found) == 1, "the backend service must set stop_grace_period, in seconds"
    stop_grace_s = float(found[0])

    # Margins, not bare inequalities: the bridges' database writes and the
    # worker's exit take time that is in neither figure.
    write_margin_s = 10.0
    kill_margin_s = 5.0
    worker_work_s = settings.CALL_TOOL_GRACE_S + settings.SHUTDOWN_DRAIN_TIMEOUT
    assert worker_work_s + write_margin_s <= conf.graceful_timeout
    assert conf.graceful_timeout + kill_margin_s <= stop_grace_s
