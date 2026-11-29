"""One failed call can be followed through the logs, OpenAI's side included.

Everything here is fake: ``connection`` is an async iterator of the events the
SDK would yield and ``client.realtime.connect`` is a stub, so nothing touches
the network. ``capture_logs`` returns what each call site passed, bound context
included, so a field a processor would add later is not what is being tested.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator  # noqa: TC003
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from structlog.testing import capture_logs
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from app.api.telephony_ws import _handle_telnyx_stream, _provider_error_ends_call
from app.core.config import settings
from app.monitoring import metrics
from app.services import gpt_realtime
from app.services.gpt_realtime import GPTRealtimeSession, RealtimeConnectError

CALL_ID = "call-abc-123"
OPENAI_SESSION = "sess_openai_789"


@pytest.fixture(autouse=True)
def _capturable_loggers(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Let ``capture_logs`` see loggers that ``app.main`` configured to cache.

    Same approach as ``tests/websocket/test_log_pii.py``: uncached loggers and a
    DEBUG filter for the test, the original configuration restored after.
    """
    monkeypatch.setattr(settings, "ENABLE_PROMETHEUS_METRICS", True)
    saved = structlog.get_config()
    structlog.configure(
        cache_logger_on_first_use=False,
        wrapper_class=structlog.make_filtering_bound_logger(logging.DEBUG),
    )
    monkeypatch.setattr(gpt_realtime, "logger", structlog.get_logger())
    yield
    structlog.configure(**saved)


def _created() -> SimpleNamespace:
    return SimpleNamespace(
        type="session.created", session=SimpleNamespace(id=OPENAI_SESSION, model="m")
    )


def _error(message: str = "boom", **overrides: Any) -> SimpleNamespace:
    fields: dict[str, Any] = {
        "type": "invalid_request_error",
        "code": "invalid_value",
        "message": message,
        "param": "session.audio.input.format",
        "event_id": "event_client_42",
    }
    fields.update(overrides)
    return SimpleNamespace(type="error", error=SimpleNamespace(**fields))


class _Events:
    def __init__(self, events: list[Any], delay: float = 0.0) -> None:
        self._events = events
        self._delay = delay

    async def __aiter__(self) -> AsyncIterator[Any]:
        for event in self._events:
            if self._delay:
                await asyncio.sleep(self._delay)
            yield event


def _session(**kwargs: Any) -> GPTRealtimeSession:
    return GPTRealtimeSession(
        db=MagicMock(), user_id=1, agent_config={"pricing_tier": "premium"}, **kwargs
    )


def _record(logs: list[dict[str, Any]], event: str) -> dict[str, Any]:
    matches = [r for r in logs if r["event"] == event]
    assert matches, [r["event"] for r in logs]
    return matches[0]


class TestModelErrorLog:
    @pytest.mark.asyncio
    async def test_an_error_names_the_call_and_openais_session_and_the_causing_event(
        self,
    ) -> None:
        session = _session(call_id=CALL_ID)
        session.connection = _Events([_created(), _error()])

        with capture_logs() as logs:
            await session.process_realtime_events()

        record = _record(logs, "realtime_api_error")
        assert record["call_id"] == CALL_ID
        assert record["openai_session_id"] == OPENAI_SESSION
        assert record["error_code"] == "invalid_value"
        assert record["error_type"] == "invalid_request_error"
        assert record["error_event_id"] == "event_client_42"
        assert record["error_param"] == "session.audio.input.format"
        assert record["log_level"] == "error"

    @pytest.mark.asyncio
    async def test_openais_session_id_is_logged_once_and_stays_bound(self) -> None:
        session = _session(call_id=CALL_ID)
        session.connection = _Events([_created(), _created(), _error()])

        with capture_logs() as logs:
            await session.process_realtime_events()

        created = [r for r in logs if r["event"] == "realtime_session_created"]
        assert len(created) == 1
        assert created[0]["log_level"] == "info"
        assert created[0]["openai_session_id"] == OPENAI_SESSION

    @pytest.mark.asyncio
    async def test_a_tool_call_line_carries_the_call_id(self) -> None:
        session = _session(call_id=CALL_ID)
        session.handle_tool_call = AsyncMock(return_value={"success": True})  # type: ignore[method-assign]
        session.connection = MagicMock(
            conversation=MagicMock(item=MagicMock(create=AsyncMock())),
            response=MagicMock(create=AsyncMock()),
        )
        event = SimpleNamespace(call_id="tool-call-1", name="lookup", arguments="{}")

        with capture_logs() as logs:
            await session.handle_function_call_event(event)

        done = _record(logs, "function_call_completed")
        assert done["call_id"] == CALL_ID
        assert done["tool_call_id"] == "tool-call-1"


class TestErrorMessageIsSafe:
    @pytest.mark.asyncio
    async def test_a_token_in_a_url_in_the_message_is_redacted(self) -> None:
        secret = "s3cr3t-token-value"
        message = f"bad request to wss://host/ws?token={secret}&x=1 and api_key={secret}"
        session = _session(call_id=CALL_ID)
        session.connection = _Events([_created(), _error(message)])

        with capture_logs() as logs:
            await session.process_realtime_events()

        assert secret not in json.dumps(logs, default=str)
        assert "token=" in _record(logs, "realtime_api_error")["error_message"]

    def test_the_phone_bridge_redacts_a_token_in_the_message_too(self) -> None:
        """The bridge logs its own errors (the session loop is not what runs on a call)."""
        secret = "s3cr3t-token-value"
        event = _error(f"rejected wss://host/ws?token={secret}&x=1")

        with capture_logs() as logs:
            ends = _provider_error_ends_call(event, structlog.get_logger())

        assert ends is True
        assert secret not in json.dumps(logs, default=str)

    def test_the_phone_bridge_logs_the_session_param_and_causing_event(self) -> None:
        with capture_logs() as logs:
            _provider_error_ends_call(_error(), structlog.get_logger(), None, OPENAI_SESSION)

        record = _record(logs, "realtime_provider_error")
        assert record["openai_session_id"] == OPENAI_SESSION
        assert record["error_event_id"] == "event_client_42"
        assert record["error_param"] == "session.audio.input.format"

    @pytest.mark.asyncio
    async def test_a_long_message_is_cut(self) -> None:
        session = _session(call_id=CALL_ID)
        session.connection = _Events([_created(), _error("x " * 5000)])

        with capture_logs() as logs:
            await session.process_realtime_events()

        assert len(_record(logs, "realtime_api_error")["error_message"]) <= 310


def _handshake_response(request_id: str | None) -> Any:
    headers = Headers({"x-request-id": request_id} if request_id else {})
    return Response(101, "Switching Protocols", headers)


def _connect_stub(outcomes: list[Any], connection: Any) -> Any:
    def connect(*, model: str) -> Any:
        outcome = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]

        class _Manager:
            async def __aenter__(self) -> Any:
                if isinstance(outcome, BaseException):
                    raise outcome
                return connection

        return _Manager()

    return connect


def _connectable(outcomes: list[Any], connection: Any) -> GPTRealtimeSession:
    session = _session(call_id=CALL_ID)
    session.client = SimpleNamespace(  # type: ignore[assignment]
        realtime=SimpleNamespace(connect=_connect_stub(outcomes, connection))
    )
    session._openai_provider = "openai"
    session._azure_deployment_name = None
    session._configure_session = AsyncMock()  # type: ignore[method-assign]
    return session


def _sample(name: str, labels: dict[str, str]) -> float:
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


class TestHandshakeRequestId:
    @pytest.mark.asyncio
    async def test_the_request_id_of_the_accepted_handshake_is_logged(self) -> None:
        connection = SimpleNamespace(
            _connection=SimpleNamespace(response=_handshake_response("req_ok_1"))
        )
        session = _connectable([connection], connection)

        with capture_logs() as logs:
            await session._connect_realtime_api()

        assert session.openai_request_id == "req_ok_1"
        assert _record(logs, "realtime_connection_established")["openai_request_id"] == "req_ok_1"

    @pytest.mark.asyncio
    async def test_the_request_id_of_a_refused_handshake_is_logged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 0.0)
        refused = InvalidStatus(Response(401, "x", Headers({"x-request-id": "req_bad_9"}), b""))
        session = _connectable([refused], object())

        with capture_logs() as logs, pytest.raises(RealtimeConnectError):
            await session._connect_realtime_api()

        assert _record(logs, "realtime_handshake_failed")["openai_request_id"] == "req_bad_9"


class TestHistograms:
    @pytest.mark.asyncio
    async def test_connect_time_is_observed_once_with_retries_included(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.services.gpt_realtime._CONNECT_BACKOFF_BASE_S", 0.05)
        refused = InvalidStatus(Response(503, "x", Headers(), b""))
        labels = {"provider": "openai", "tier": "premium", "outcome": "ok"}
        count = "synthiq_realtime_connect_seconds_count"
        total = "synthiq_realtime_connect_seconds_sum"
        before = (_sample(count, labels), _sample(total, labels))

        await _connectable([refused, object()], object())._connect_realtime_api()

        assert _sample(count, labels) == before[0] + 1
        assert _sample(total, labels) - before[1] >= 0.02  # the backoff is inside it

    @pytest.mark.asyncio
    async def test_time_to_first_audio_is_observed_once_per_call(self) -> None:
        delta = base64.b64encode(b"\x00" * 160).decode()
        audio = SimpleNamespace(type="response.output_audio.delta", delta=delta, item_id="i1")
        realtime = SimpleNamespace(
            connection=_Events([audio, audio], delay=0.05),
            agent_config={"pricing_tier": "premium-mini"},
            openai_session_id=None,
            trigger_initial_greeting=AsyncMock(return_value=False),
        )
        start = {"event": "start", "stream_id": "s1", "start": {"call_control_id": "cc1"}}
        frames = [json.dumps(start)]

        async def receive_text() -> str:
            if frames:
                return frames.pop(0)
            await asyncio.Event().wait()
            raise AssertionError("unreachable")

        websocket = MagicMock(receive_text=receive_text, send_text=AsyncMock(), close=AsyncMock())
        labels = {"provider": "telnyx", "tier": "premium-mini"}
        count = "synthiq_realtime_first_audio_seconds_count"
        total = "synthiq_realtime_first_audio_seconds_sum"
        before = (_sample(count, labels), _sample(total, labels))

        await _handle_telnyx_stream(websocket, realtime, MagicMock())  # type: ignore[arg-type]

        assert websocket.send_text.await_count == 2
        assert _sample(count, labels) == before[0] + 1
        assert 0.03 <= _sample(total, labels) - before[1] < 5


class _Headers:
    """Headers that record which names were asked for."""

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values
        self.asked: list[str] = []

    def get(self, name: str, default: Any = None) -> Any:
        self.asked.append(name)
        return self.values.get(name, default)

    def __iter__(self) -> Any:
        raise AssertionError("headers must not be enumerated")

    def items(self) -> Any:
        raise AssertionError("headers must not be enumerated")


class _RaisingConnection:
    @property
    def _connection(self) -> Any:
        raise RuntimeError("sdk changed")


class TestRequestIdIsBestEffort:
    @pytest.mark.asyncio
    async def test_only_x_request_id_is_read_from_the_headers(self) -> None:
        headers = _Headers(
            {"x-request-id": "req_1", "authorization": "Bearer sk-secret", "set-cookie": "s=1"}
        )
        connection = SimpleNamespace(
            _connection=SimpleNamespace(response=SimpleNamespace(headers=headers))
        )
        session = _connectable([connection], connection)

        with capture_logs() as logs:
            await session._connect_realtime_api()

        assert headers.asked == ["x-request-id"]
        assert "sk-secret" not in json.dumps(logs, default=str)

    @pytest.mark.asyncio
    async def test_a_connection_without_the_private_attribute_still_connects(self) -> None:
        connection = object()
        session = _connectable([connection], connection)

        with capture_logs() as logs:
            await session._connect_realtime_api()

        assert session.connection is connection
        assert session.openai_request_id is None
        assert "openai_request_id" not in _record(logs, "realtime_connection_established")

    @pytest.mark.asyncio
    async def test_a_connection_whose_attribute_raises_still_connects_silently(self) -> None:
        connection = _RaisingConnection()
        session = _connectable([connection], connection)

        with capture_logs() as logs:
            await session._connect_realtime_api()

        assert session.connection is connection
        assert session.openai_request_id is None
        assert not [r for r in logs if r["log_level"] in ("warning", "error")]


class TestConnectOutcome:
    @pytest.mark.asyncio
    async def test_a_connect_that_gave_up_is_observed_as_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 0.3)
        monkeypatch.setattr("app.services.gpt_realtime._CONNECT_BACKOFF_BASE_S", 0.05)
        # The backoff is jittered, so without this the sleeps before giving up range from
        # about 0.08 s to 0.2 s and a fixed lower bound fails at random. Taking the top of the
        # jitter range makes them exactly 0.05 s and 0.1 s: the third, 0.2 s, would pass the
        # 0.3 s budget, so it gives up there.
        monkeypatch.setattr("app.services.gpt_realtime.random.uniform", lambda _a, b: b)
        refused = InvalidStatus(Response(503, "x", Headers(), b""))
        failed = {"provider": "openai", "tier": "premium", "outcome": "failed"}
        ok = {**failed, "outcome": "ok"}
        count = "synthiq_realtime_connect_seconds_count"
        total = "synthiq_realtime_connect_seconds_sum"
        before = (_sample(count, failed), _sample(total, failed), _sample(count, ok))

        with pytest.raises(RealtimeConnectError):
            await _connectable([refused], object())._connect_realtime_api()

        assert _sample(count, failed) == before[0] + 1
        # The two backoff sleeps (0.15 s) are inside the observed connect time.
        assert _sample(total, failed) - before[1] >= 0.15
        assert _sample(count, ok) == before[2]


class TestLabelFallback:
    def test_an_unknown_provider_or_tier_is_labelled_other(self) -> None:
        connect = {"provider": "other", "tier": "other", "outcome": "ok"}
        audio = {"provider": "other", "tier": "other"}
        c0 = _sample("synthiq_realtime_connect_seconds_count", connect)
        a0 = _sample("synthiq_realtime_first_audio_seconds_count", audio)

        metrics.record_realtime_connect("customer-supplied-9", {"x": 1}, 0.1)
        metrics.record_first_audio("sip-42", "enterprise-77", 0.1)

        assert _sample("synthiq_realtime_connect_seconds_count", connect) == c0 + 1
        assert _sample("synthiq_realtime_first_audio_seconds_count", audio) == a0 + 1
