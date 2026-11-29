"""The call's row ends when its media stream ends, whatever the carrier does next.

The row used to stay ``ringing`` with a duration of 0 until a carrier status
callback arrived, and whether Telnyx posts one for an inbound TeXML call is not
determined. The stream's end is the one thing this process always sees, so it
closes an open row (``completed``, or ``failed`` when our side ended the call),
and a callback in either order can neither reopen nor rewrite it.

Both carriers run the same scenarios through the real endpoints and the real
signed status webhooks; the model and the QA trigger are the only stand-ins.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import pytest
from httpx import ASGITransport, AsyncClient

from app.api import telephony_ws
from app.core.config import settings
from app.main import app
from app.models.call_record import CallStatus
from tests.websocket.test_call_bridge_teardown import (
    CARRIERS,
    _carrier_closed,
    _closed_within,
    _session,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    open_call,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)
from tests.websocket.test_twilio_stream_auth import PUBLIC_ORIGIN, _signature

if TYPE_CHECKING:
    import uuid

TELNYX_ORIGIN = "https://voice.example.com"


@pytest.fixture
def qa_triggers(monkeypatch: pytest.MonkeyPatch) -> list[uuid.UUID]:
    """Record QA evaluations instead of running them (they open their own session)."""
    triggered: list[uuid.UUID] = []

    async def _trigger(call_id: uuid.UUID, workspace_id: uuid.UUID | None = None) -> None:
        triggered.append(call_id)

    monkeypatch.setattr("app.api.telephony.trigger_qa_evaluation", _trigger)
    return triggered


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """What the route reported to the metrics: ("failed", error_type) or ("completed", "")."""
    calls: list[tuple[str, str]] = []

    def _failed(agent_id: str, error_type: str) -> None:
        calls.append(("failed", error_type))

    def _completed(agent_id: str, duration_seconds: float) -> None:
        calls.append(("completed", ""))

    monkeypatch.setattr(telephony_ws, "record_call_failed", _failed)
    monkeypatch.setattr(telephony_ws, "record_call_completed", _completed)
    return calls


async def _status_callback(
    carrier: str,
    call_id: str,
    status: str,
    duration: str,
    env: dict[str, Any],
) -> None:
    """Post a genuinely signed carrier status callback."""
    params = {"CallSid": call_id, "CallStatus": status, "CallDuration": duration}
    if carrier == "telnyx":
        body = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items()).encode()
        path, base = "/webhooks/telnyx/status", TELNYX_ORIGIN
        headers = {"content-type": "application/x-www-form-urlencoded", **env["sign"](body)}
    else:
        body = urlencode(params).encode()
        path, base = "/webhooks/twilio/status", "http://internal:8000"
        headers = {
            "content-type": "application/x-www-form-urlencoded",
            "X-Twilio-Signature": _signature(f"{PUBLIC_ORIGIN}{path}", params),
        }
    async with AsyncClient(transport=ASGITransport(app=app), base_url=base) as client:
        response = await client.post(path, content=body, headers=headers)
    assert response.status_code == 200, response.text


@pytest.fixture
def carrier_env(
    request: pytest.FixtureRequest,
    inbound_call_env: dict[str, Any],  # noqa: F811
    twilio_env: dict[str, Any],  # noqa: F811
) -> dict[str, Any]:
    return inbound_call_env if request.node.callspec.params["open_call"] == "telnyx" else twilio_env


async def _end_call_after(call: Any, seconds: float) -> None:
    await call.media()
    await asyncio.sleep(seconds)
    await call.stop()
    await _carrier_closed(call, deadline_s=1.0)


async def _settle() -> None:
    # The QA task is spawned, not awaited; let it run.
    await asyncio.sleep(0.1)


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestStreamEndClosesTheRow:
    @pytest.mark.asyncio
    async def test_a_call_with_no_callback_ends_completed_with_its_duration(
        self,
        open_call: Any,  # noqa: F811
        qa_triggers: list[uuid.UUID],
    ) -> None:
        async with open_call.call() as call:
            await _end_call_after(call, 1.2)
            await _closed_within(_session(), 1.0)
        await _settle()

        record = await open_call.record()
        assert record.status == CallStatus.COMPLETED.value
        assert record.duration_seconds >= 1
        assert record.ended_at is not None
        assert qa_triggers == [record.id]

    @pytest.mark.asyncio
    async def test_a_greeting_timeout_ends_the_row_failed_and_is_counted_failed(
        self,
        open_call: Any,  # noqa: F811
        monkeypatch: pytest.MonkeyPatch,
        qa_triggers: list[uuid.UUID],
        counted: list[tuple[str, str]],
    ) -> None:
        monkeypatch.setattr(settings, "REALTIME_SESSION_READY_TIMEOUT_S", 0.3)
        async with open_call.call() as call:
            await _carrier_closed(call, deadline_s=2.0)
            await _closed_within(_session(), 1.0)
        await _settle()

        record = await open_call.record()
        assert record.termination_reason == "pipeline_error"
        assert record.status == CallStatus.FAILED.value
        assert record.ended_at is not None
        assert counted == [("failed", "pipeline_error")]
        assert qa_triggers == []

    @pytest.mark.asyncio
    async def test_a_normal_call_is_still_counted_completed(
        self,
        open_call: Any,  # noqa: F811
        counted: list[tuple[str, str]],
    ) -> None:
        async with open_call.call() as call:
            await _end_call_after(call, 0.05)
            await _closed_within(_session(), 1.0)

        assert counted == [("completed", "")]


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestCarrierCallbackOrder:
    @pytest.mark.asyncio
    async def test_stream_end_then_callbacks_cannot_regress_the_row(
        self,
        open_call: Any,  # noqa: F811
        carrier_env: dict[str, Any],
        qa_triggers: list[uuid.UUID],
    ) -> None:
        async with open_call.call() as call:
            await _end_call_after(call, 0.05)
            await _closed_within(_session(), 1.0)
        await _settle()
        ended = await open_call.record()
        assert ended.status == CallStatus.COMPLETED.value

        for status, duration in (("in-progress", "0"), ("ringing", "0"), ("completed", "99")):
            await _status_callback(
                open_call.carrier_name, open_call.provider_call_id, status, duration, carrier_env
            )
        await _settle()

        after = await open_call.record()
        assert after.status == CallStatus.COMPLETED.value
        assert after.ended_at == ended.ended_at
        assert after.duration_seconds == ended.duration_seconds
        assert qa_triggers == [ended.id], "the call's side effects must fire exactly once"

    @pytest.mark.asyncio
    async def test_callback_then_stream_end_leaves_the_carriers_figures(
        self,
        open_call: Any,  # noqa: F811
        carrier_env: dict[str, Any],
        qa_triggers: list[uuid.UUID],
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            await _status_callback(
                open_call.carrier_name, open_call.provider_call_id, "in-progress", "0", carrier_env
            )
            await _status_callback(
                open_call.carrier_name, open_call.provider_call_id, "completed", "7", carrier_env
            )
            ended = await open_call.record()
            assert ended.status == CallStatus.COMPLETED.value
            assert ended.duration_seconds == 7

            await call.stop()
            await _carrier_closed(call, deadline_s=1.0)
            await _closed_within(_session(), 1.0)
        await _settle()

        after = await open_call.record()
        assert after.status == CallStatus.COMPLETED.value
        assert after.duration_seconds == 7
        assert after.ended_at == ended.ended_at
        assert qa_triggers == [ended.id]

    @pytest.mark.asyncio
    async def test_an_in_progress_callback_during_the_call_does_not_end_it(
        self,
        open_call: Any,  # noqa: F811
        carrier_env: dict[str, Any],
    ) -> None:
        async with open_call.call() as call:
            await call.media()
            await _status_callback(
                open_call.carrier_name, open_call.provider_call_id, "in-progress", "0", carrier_env
            )
            live = await open_call.record()
            assert live.status == CallStatus.IN_PROGRESS.value
            assert live.ended_at is None
            await call.stop()
            await _carrier_closed(call, deadline_s=1.0)
