"""A worker past its call cap tells the caller, writes no row, and recovers.

Covers the webhook gate (both carriers), the socket backstop, and that a slot
cannot leak: a leaked slot would refuse every caller until the process restarts.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode
from xml.etree import ElementTree as ET

import fakeredis
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.main import app
from app.models.call_record import CallRecord, CallStatus
from app.monitoring.metrics import REGISTRY
from app.services import call_admission, call_registry
from app.services.call_admission import SocketSlot, live_sockets, webhook_at_capacity
from tests.websocket import test_telnyx_inbound_call as _telnyx_tests
from tests.websocket import test_twilio_stream_auth as _twilio_tests
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_telnyx_inbound_call import (
    AGENT_NUMBER as TELNYX_NUMBER,
)
from tests.websocket.test_telnyx_inbound_call import (
    CALL_SID,
    CALLER_NUMBER,
    ULAW_FRAME,
    _FakeRealtimeSession,
    _place_webhook,
)
from tests.websocket.test_twilio_stream_auth import (
    AGENT_NUMBER as TWILIO_NUMBER,
)
from tests.websocket.test_twilio_stream_auth import (
    CALL_SID as TWILIO_SID,
)
from tests.websocket.test_twilio_stream_auth import (
    PUBLIC_ORIGIN,
    _signature,
)

telnyx_env = _telnyx_tests.inbound_call_env
twilio_ready = _twilio_tests.twilio_env


BUSY = "All our lines are busy, please call back shortly."


@pytest.fixture(autouse=True)
def _one_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GUNICORN_WORKERS", "1")
    monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", 2)


def _count_is(monkeypatch: pytest.MonkeyPatch, n: int) -> None:
    async def fake() -> int:
        return n

    monkeypatch.setattr(call_admission, "get_call_count", fake)


def _refused(provider: str, stage: str) -> float:
    return (
        REGISTRY.get_sample_value(
            "synthiq_calls_refused_total", {"provider": provider, "stage": stage}
        )
        or 0.0
    )


async def _telnyx_webhook(env: dict[str, Any]) -> Any:
    body = (
        f"CallSid={CALL_SID}&AccountSid=acct&From={CALLER_NUMBER.replace('+', '%2B')}"
        f"&To={TELNYX_NUMBER.replace('+', '%2B')}&CallStatus=ringing&Direction=inbound"
    ).encode()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://voice.example.com"
    ) as client:
        return await client.post(
            "/webhooks/telnyx/voice",
            content=body,
            headers={
                "content-type": "application/x-www-form-urlencoded",
                **env["sign"](body),
            },
        )


async def _twilio_webhook() -> Any:
    params = {
        "CallSid": TWILIO_SID,
        "From": CALLER_NUMBER,
        "To": TWILIO_NUMBER,
        "CallStatus": "ringing",
    }
    path = "/webhooks/twilio/voice"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://internal:8000"
    ) as client:
        return await client.post(
            path,
            content=urlencode(params).encode(),
            headers={
                "content-type": "application/x-www-form-urlencoded",
                "X-Twilio-Signature": _signature(f"{PUBLIC_ORIGIN}{path}", params),
            },
        )


def _assert_busy(text: str) -> None:
    document = ET.fromstring(text)  # noqa: S314
    assert document.find("./Say") is not None
    assert (document.findtext("./Say") or "").strip() == BUSY
    assert document.find("./Hangup") is not None
    assert document.find("./Connect") is None
    assert document.find(".//Stream") is None


async def _rows(env: dict[str, Any], provider_call_id: str) -> list[CallRecord]:
    async with env["session_maker"]() as session:
        result = await session.execute(
            select(CallRecord).where(CallRecord.provider_call_id == provider_call_id)
        )
        return list(result.scalars())


class TestWebhookGate:
    @pytest.mark.asyncio
    async def test_telnyx_over_the_cap_says_busy_and_hangs_up(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _count_is(monkeypatch, 2)
        before = _refused("telnyx", "webhook")

        response = await _telnyx_webhook(telnyx_env)

        assert response.status_code == 200
        _assert_busy(response.text)
        assert _refused("telnyx", "webhook") == before + 1
        # A refused call is not a conversation: no row of any status.
        assert await _rows(telnyx_env, CALL_SID) == []

    @pytest.mark.asyncio
    async def test_twilio_over_the_cap_says_busy_and_hangs_up(
        self,
        twilio_ready: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _count_is(monkeypatch, 2)
        before = _refused("twilio", "webhook")

        response = await _twilio_webhook()

        assert response.status_code == 200
        _assert_busy(response.text)
        assert _refused("twilio", "webhook") == before + 1

    @pytest.mark.asyncio
    async def test_under_the_cap_is_the_normal_document(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _count_is(monkeypatch, 1)
        before = _refused("telnyx", "webhook")

        response = await _telnyx_webhook(telnyx_env)

        assert response.status_code == 200
        assert ET.fromstring(response.text).find("./Connect/Stream") is not None  # noqa: S314
        assert BUSY not in response.text
        assert _refused("telnyx", "webhook") == before
        assert len(await _rows(telnyx_env, CALL_SID)) == 1

    @pytest.mark.asyncio
    async def test_the_limit_is_per_worker_times_workers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GUNICORN_WORKERS", "3")
        _count_is(monkeypatch, 5)
        assert await webhook_at_capacity() is False  # 2 x 3 = 6
        _count_is(monkeypatch, 6)
        assert await webhook_at_capacity() is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("disabled", [0, -1])
    async def test_disabled_means_no_cap(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
        disabled: int,
    ) -> None:
        monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", disabled)
        _count_is(monkeypatch, 10_000)

        response = await _telnyx_webhook(telnyx_env)

        assert ET.fromstring(response.text).find("./Connect/Stream") is not None  # noqa: S314
        assert SocketSlot().acquire()  # the socket side is off too
        call_admission._live_sockets = 0


class TestSocketBackstop:
    @pytest.mark.asyncio
    async def test_a_socket_past_the_cap_is_closed_and_its_row_is_failed(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)
        query = await _place_webhook(telnyx_env)
        held = SocketSlot()
        assert held.acquire()
        before = _refused("telnyx", "socket")
        try:
            async with ASGIWebSocketClient(
                app,
                f"/ws/telephony/telnyx/{telnyx_env['agent'].id}",
                query_string=query,
            ) as ws:
                await ws.drain(deadline_s=1.0)
                assert ws.close_code == call_admission.SOCKET_CAPACITY_CLOSE
        finally:
            held.release()

        assert _FakeRealtimeSession.opened == 0
        assert _refused("telnyx", "socket") == before + 1
        (row,) = await _rows(telnyx_env, CALL_SID)
        assert row.status == CallStatus.FAILED.value
        assert live_sockets() == 0

    @pytest.mark.asyncio
    async def test_the_slot_is_free_again_after_a_call_ends(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)
        query = await _place_webhook(telnyx_env)
        async with ASGIWebSocketClient(
            app,
            f"/ws/telephony/telnyx/{telnyx_env['agent'].id}",
            query_string=query,
        ) as ws:
            await ws.send_json(
                {"event": "start", "stream_id": "s", "start": {"call_control_id": CALL_SID}}
            )
            await ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})
            await ws.drain(deadline_s=0.5)
            assert live_sockets() == 1
            await ws.send_json({"event": "stop"})
            await ws.drain(deadline_s=0.5)

        assert live_sockets() == 0

    @pytest.mark.asyncio
    async def test_an_error_path_does_not_leak_the_slot(
        self,
        telnyx_env: dict[str, Any],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The model session failing to start must still give the slot back."""
        monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)

        def boom(**_: Any) -> None:
            raise RuntimeError("model unreachable")

        monkeypatch.setattr("app.api.telephony_ws.GPTRealtimeSession", boom)
        query = await _place_webhook(telnyx_env)
        async with ASGIWebSocketClient(
            app,
            f"/ws/telephony/telnyx/{telnyx_env['agent'].id}",
            query_string=query,
        ) as ws:
            await ws.drain(deadline_s=1.0)

        assert live_sockets() == 0
        assert SocketSlot().acquire(), "a failed call left the worker permanently full"
        call_admission._live_sockets = 0


class TestSlotAccounting:
    def test_release_is_idempotent_and_only_frees_what_was_taken(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)
        a, b = SocketSlot(), SocketSlot()
        assert a.acquire()
        assert not b.acquire()
        b.release()  # never held: must not free a's place
        assert live_sockets() == 1
        a.release()
        a.release()
        assert live_sockets() == 0
        assert b.acquire()
        b.release()

    @pytest.mark.asyncio
    async def test_the_registry_count_drops_when_a_call_unregisters(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        redis = fakeredis.FakeAsyncRedis(decode_responses=True)

        async def get_redis() -> Any:
            return redis

        monkeypatch.setattr(call_registry, "get_redis", get_redis)
        monkeypatch.setattr(settings, "ENABLE_CALL_REGISTRY", True)
        monkeypatch.setattr(call_admission, "get_call_count", call_registry.get_call_count)
        try:
            await call_registry.register_call("c1", "agent")
            await call_registry.register_call("c2", "agent")
            assert await webhook_at_capacity() is True
            await call_registry.unregister_call("c1")
            assert await webhook_at_capacity() is False
        finally:
            await redis.aclose()
