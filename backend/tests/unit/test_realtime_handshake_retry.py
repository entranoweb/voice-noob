"""The Realtime handshake retry and the whole-tool timeout.

A handshake the provider refuses with 429 or 5xx is retried briefly; a bad key
or model (any other 4xx) is not. A tool that hangs hands the model an error
result instead of leaving the caller in dead air. Nothing here touches the
network: ``client.realtime.connect`` is a fake that raises what the SDK raises,
``websockets.exceptions.InvalidStatus`` (see ``_handshake_status``).
"""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from app.api import telephony_ws
from app.api.telephony_ws import _BridgeState, _provider_error_ends_call, _run_tool_call
from app.core.config import settings
from app.monitoring import metrics
from app.services.gpt_realtime import GPTRealtimeSession, RealtimeConnectError


def _rejection(status: int, code: str | None = None) -> InvalidStatus:
    body = json.dumps({"error": {"code": code}}).encode() if code else b""
    return InvalidStatus(Response(status, "x", Headers(), body))


class _FakeConnect:
    """Stands in for ``client.realtime.connect(model=...)``: one outcome per try."""

    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.attempts = 0
        self.connection = object()

    def __call__(self, *, model: str) -> Any:
        self.attempts += 1
        outcome = self.outcomes.pop(0) if len(self.outcomes) > 1 else self.outcomes[0]
        connection = self.connection

        class _Manager:
            async def __aenter__(self) -> Any:
                if isinstance(outcome, BaseException):
                    raise outcome
                return connection

        return _Manager()


def _session(connect: _FakeConnect) -> GPTRealtimeSession:
    session = GPTRealtimeSession(db=MagicMock(), user_id=1, agent_config={}, workspace_id=None)
    session.client = SimpleNamespace(realtime=SimpleNamespace(connect=connect))  # type: ignore[assignment]
    session._openai_provider = "openai"
    session._azure_deployment_name = None
    session._configure_session = AsyncMock()  # type: ignore[method-assign]
    return session


@pytest.fixture(autouse=True)
def _fast_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.gpt_realtime._CONNECT_BACKOFF_BASE_S", 0.01)
    monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 3.0)


class TestHandshakeRetry:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    async def test_a_refusal_then_success_connects_after_one_retry(self, status: int) -> None:
        connect = _FakeConnect([_rejection(status), "ok"])
        session = _session(connect)

        await session._connect_realtime_api()

        assert connect.attempts == 2
        assert session.connection is connect.connection

    @pytest.mark.asyncio
    async def test_a_connect_error_is_retried(self) -> None:
        connect = _FakeConnect([ConnectionRefusedError("down"), "ok"])
        session = _session(connect)

        await session._connect_realtime_api()

        assert connect.attempts == 2

    @pytest.mark.asyncio
    async def test_a_persistent_429_gives_up_within_the_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 0.3)
        monkeypatch.setattr("app.services.gpt_realtime._CONNECT_BACKOFF_BASE_S", 0.05)
        connect = _FakeConnect([_rejection(429, "rate_limit_exceeded")])
        session = _session(connect)

        started = time.monotonic()
        with pytest.raises(RealtimeConnectError) as raised:
            await session._connect_realtime_api()
        elapsed = time.monotonic() - started

        assert elapsed < 0.3 + 0.05, elapsed
        assert connect.attempts > 1
        assert raised.value.code == "rate_limit_exceeded"
        assert raised.value.status == 429

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    async def test_a_4xx_other_than_429_is_not_retried(self, status: int) -> None:
        connect = _FakeConnect([_rejection(status), "ok"])
        session = _session(connect)

        with pytest.raises(RealtimeConnectError) as raised:
            await session._connect_realtime_api()

        assert connect.attempts == 1
        assert raised.value.status == status
        assert raised.value.code == f"handshake_http_{status}"

    @pytest.mark.asyncio
    async def test_a_zero_budget_means_one_attempt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 0.0)
        connect = _FakeConnect([_rejection(429), "ok"])

        with pytest.raises(RealtimeConnectError):
            await _session(connect)._connect_realtime_api()

        assert connect.attempts == 1

    @pytest.mark.asyncio
    async def test_a_final_failure_is_counted_by_code_and_logged_with_it(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        counted: list[str | None] = []
        monkeypatch.setattr("app.services.gpt_realtime.record_fatal_provider_error", counted.append)
        session = _session(_FakeConnect([_rejection(401, "invalid_api_key")]))

        with structlog.testing.capture_logs() as logs, pytest.raises(RealtimeConnectError):
            await session._connect_realtime_api()

        assert counted == ["invalid_api_key"]
        failed = [e for e in logs if e["event"] == "realtime_handshake_failed"]
        assert failed[0]["error_code"] == "invalid_api_key"
        assert failed[0]["log_level"] == "error"


class TestPerAttemptBudget:
    @pytest.mark.asyncio
    async def test_a_connect_that_hangs_is_cut_off_within_the_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_CONNECT_RETRY_BUDGET_S", 0.2)
        monkeypatch.setattr("app.services.gpt_realtime._MIN_ATTEMPT_S", 0.05, raising=False)

        class _Hang:
            async def __aenter__(self) -> Any:
                await asyncio.sleep(2)

        session = _session(_FakeConnect([None]))
        session.client = SimpleNamespace(  # type: ignore[assignment]
            realtime=SimpleNamespace(connect=lambda **_: _Hang())
        )

        started = time.monotonic()
        with pytest.raises(RealtimeConnectError) as raised:
            await session._connect_realtime_api()

        assert time.monotonic() - started < 0.2 + 0.15
        assert raised.value.code == "handshake_timeout"


class TestQuotaIsNotRetried:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "code", ["insufficient_quota", "billing_hard_limit_reached", "billing_not_active"]
    )
    async def test_a_429_for_quota_or_billing_is_not_retried(self, code: str) -> None:
        connect = _FakeConnect([_rejection(429, code), "ok"])

        with pytest.raises(RealtimeConnectError) as raised:
            await _session(connect)._connect_realtime_api()

        assert connect.attempts == 1
        assert raised.value.code == code


class TestSocketIsNotLeaked:
    @pytest.mark.asyncio
    async def test_a_session_that_fails_to_configure_closes_the_socket(self) -> None:
        connect = _FakeConnect(["ok"])
        connection = MagicMock()
        connection.close = AsyncMock()
        connect.connection = connection
        session = _session(connect)
        session._configure_session = AsyncMock(side_effect=RuntimeError("bad session"))  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="bad session"):
            await session._connect_realtime_api()

        connection.close.assert_awaited_once()
        assert session.connection is None


class TestWholeToolTimeout:
    @pytest.fixture
    def session(self, monkeypatch: pytest.MonkeyPatch) -> GPTRealtimeSession:
        monkeypatch.setattr(settings, "TOOL_CALL_TIMEOUT_S", 0.05)
        realtime = GPTRealtimeSession(db=MagicMock(), user_id=1, agent_config={}, workspace_id=None)
        realtime.connection = MagicMock()
        realtime.connection.conversation.item.create = AsyncMock()
        realtime.connection.response.create = AsyncMock()
        return realtime

    @staticmethod
    def _event() -> Any:
        return SimpleNamespace(call_id="fc-1", name="book_appointment", arguments="{}")

    @pytest.mark.asyncio
    async def test_a_hanging_tool_returns_an_error_the_model_is_given(
        self, session: GPTRealtimeSession
    ) -> None:
        cancelled = asyncio.Event()

        async def hang(_: dict[str, Any]) -> dict[str, Any]:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return {"success": True}

        session.handle_tool_call = hang  # type: ignore[method-assign]

        with structlog.testing.capture_logs() as logs:
            result = await session.handle_function_call_event(self._event())

        assert result["success"] is False
        assert "timed out" in result["error"]
        assert cancelled.is_set(), "the tool was left running"
        sent = session.connection.conversation.item.create.await_args.kwargs["item"]
        assert sent["call_id"] == "fc-1"
        assert json.loads(sent["output"])["success"] is False
        session.connection.response.create.assert_awaited_once()
        timeout_logs = [e for e in logs if e["event"] == "tool_call_timeout"]
        assert timeout_logs[0]["tool_call_id"] == "fc-1"
        assert timeout_logs[0]["tool_name"] == "book_appointment"

    @pytest.mark.asyncio
    async def test_a_tool_inside_the_limit_is_untouched(self, session: GPTRealtimeSession) -> None:
        async def quick(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = quick  # type: ignore[method-assign]

        assert (await session.handle_function_call_event(self._event()))["success"] is True

    @pytest.mark.asyncio
    async def test_executing_a_call_sends_its_output_and_never_asks_for_a_response(
        self, session: GPTRealtimeSession
    ) -> None:
        async def quick(_: dict[str, Any]) -> dict[str, Any]:
            return {"success": True}

        session.handle_tool_call = quick  # type: ignore[method-assign]

        await session.execute_function_call(self._event())

        sent = session.connection.conversation.item.create.await_args.kwargs["item"]
        assert sent["type"] == "function_call_output"
        assert sent["call_id"] == "fc-1"
        session.connection.response.create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_tool_that_raises_still_gives_the_model_an_output(
        self, session: GPTRealtimeSession
    ) -> None:
        async def boom(_: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("crm exploded")

        session.handle_tool_call = boom  # type: ignore[method-assign]

        result = await session.execute_function_call(self._event())

        assert result["success"] is False
        sent = session.connection.conversation.item.create.await_args.kwargs["item"]
        assert json.loads(sent["output"])["success"] is False
        assert "crm exploded" not in sent["output"]

    @pytest.mark.asyncio
    async def test_the_idle_clock_restarts_when_the_tool_times_out(
        self, session: GPTRealtimeSession
    ) -> None:
        async def hang(_: dict[str, Any]) -> dict[str, Any]:
            await asyncio.sleep(60)
            return {}

        session.handle_tool_call = hang  # type: ignore[method-assign]
        state = _BridgeState()
        state.last_activity = time.monotonic() - 1000.0

        await _run_tool_call(
            self._event(),
            realtime_session=session,
            turns=MagicMock(),
            log=MagicMock(),
            state=state,
        )

        assert state.tools_in_flight == 0
        assert state.tools_idle.is_set()
        assert time.monotonic() - state.last_activity < 1.0, "idle clock not restarted"


class TestFatalMetricLabelIsBounded:
    @pytest.mark.parametrize(
        ("code", "label"),
        [
            ("rate_limit_exceeded", "rate_limit_exceeded"),
            ("insufficient_quota", "insufficient_quota"),
            ("handshake_http_418", "handshake_4xx"),
            ("handshake_http_503", "handshake_5xx"),
            ("some_new_code_from_the_provider", "other"),
            (None, "other"),
            ("", "other"),
        ],
    )
    def test_codes_map_to_a_fixed_set(
        self, monkeypatch: pytest.MonkeyPatch, code: str | None, label: str
    ) -> None:
        monkeypatch.setattr(settings, "ENABLE_PROMETHEUS_METRICS", True)
        labels = {"error_code": label}
        name = "synthiq_realtime_provider_errors_fatal_total"
        before = metrics.REGISTRY.get_sample_value(name, labels) or 0

        metrics.record_fatal_provider_error(code)

        assert (metrics.REGISTRY.get_sample_value(name, labels) or 0) == before + 1


class TestFatalProviderErrorMetric:
    def test_a_fatal_error_is_counted_by_code(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "ENABLE_PROMETHEUS_METRICS", True)
        labels = {"error_code": "rate_limit_exceeded"}
        before = metrics.REGISTRY.get_sample_value(
            "synthiq_realtime_provider_errors_fatal_total", labels
        )

        ends = _provider_error_ends_call(
            SimpleNamespace(
                error=SimpleNamespace(type="x", code="rate_limit_exceeded", message="m")
            ),
            MagicMock(),
        )

        after = metrics.REGISTRY.get_sample_value(
            "synthiq_realtime_provider_errors_fatal_total", labels
        )
        assert ends is True
        assert (after or 0) == (before or 0) + 1

    def test_a_benign_error_is_not_counted_as_fatal(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fatal: list[Any] = []
        monkeypatch.setattr(telephony_ws, "record_fatal_provider_error", fatal.append)

        ends = _provider_error_ends_call(
            SimpleNamespace(
                error=SimpleNamespace(type="x", code="input_audio_buffer_commit_empty", message="m")
            ),
            MagicMock(),
        )

        assert ends is False
        assert fatal == []
