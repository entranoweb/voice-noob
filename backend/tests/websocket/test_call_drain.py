"""A deploy's SIGTERM drains: new calls are refused, live calls run to their end.

Three layers, each with fake websockets and no network beyond loopback:

* ``run_drain`` on a fake clock (waits, cap, skip, metrics);
* the real webhooks and the real Telnyx media endpoint through the ASGI client
  (a call already answered survives, a new one is refused);
* ``DrainingServer`` as a real uvicorn server on loopback, signalled the way
  gunicorn signals a worker.
"""

from __future__ import annotations

import asyncio
import signal
import socket
from typing import Any, Self
from xml.etree import ElementTree as ET

import httpx
import pytest
import structlog
import websockets
from fastapi import FastAPI, WebSocket
from httpx import ASGITransport, AsyncClient
from uvicorn import Config

from app.core.drain_worker import DrainingServer
from app.main import app
from app.monitoring.metrics import REGISTRY
from app.services import call_admission, drain
from app.services.call_admission import DRAIN_MESSAGE, SocketSlot, live_sockets
from tests.websocket import test_telnyx_inbound_call as _telnyx_tests
from tests.websocket import test_twilio_stream_auth as _twilio_tests
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_call_admission import _refused, _rows
from tests.websocket.test_telnyx_inbound_call import (
    CALL_SID,
    ULAW_FRAME,
    _FakeRealtimeSession,
    _place_webhook,
)

telnyx_env = _telnyx_tests.inbound_call_env
twilio_ready = _twilio_tests.twilio_env


@pytest.fixture(autouse=True)
def _clean_drain_state() -> Any:
    drain.reset_for_tests()
    call_admission._live_sockets = 0
    yield
    drain.reset_for_tests()
    call_admission._live_sockets = 0


def _gauge(name: str) -> float:
    return REGISTRY.get_sample_value(name) or 0.0


class _Clock:
    """A clock whose only movement is the sleeps the drain asks for."""

    def __init__(self) -> None:
        self.now = 0.0
        self.on_sleep: Any = None

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.on_sleep is not None:
            self.on_sleep(self.now)
        await asyncio.sleep(0)


class TestRunDrain:
    @pytest.mark.asyncio
    async def test_it_waits_for_the_live_call_and_returns_when_it_ends(self) -> None:
        clock = _Clock()
        live = {"n": 2}

        def one_call_ends_at_30_the_other_at_95(now: float) -> None:
            live["n"] = 2 if now < 30 else 1 if now < 95 else 0

        clock.on_sleep = one_call_ends_at_30_the_other_at_95

        result = await drain.run_drain(
            600, live_calls=lambda: live["n"], clock=clock, sleep=clock.sleep
        )

        assert result.drained is True
        assert result.cut == 0
        assert 95 <= result.elapsed_s < 100
        assert drain.is_draining()

    @pytest.mark.asyncio
    async def test_a_call_that_outlasts_the_cap_is_counted_as_cut(self) -> None:
        clock = _Clock()
        before = _gauge("synthiq_drain_calls_cut_total")

        result = await drain.run_drain(60, live_calls=lambda: 3, clock=clock, sleep=clock.sleep)

        assert result.drained is False
        assert result.cut == 3
        assert 60 <= result.elapsed_s < 62
        assert _gauge("synthiq_drain_calls_cut_total") == before + 3

    @pytest.mark.asyncio
    async def test_no_live_calls_means_no_wait(self) -> None:
        clock = _Clock()
        result = await drain.run_drain(600, live_calls=lambda: 0, clock=clock, sleep=clock.sleep)
        assert result.drained is True
        assert clock.now == 0

    @pytest.mark.asyncio
    async def test_skip_stops_the_wait_and_reports_the_calls_it_leaves(self) -> None:
        clock = _Clock()
        skip = asyncio.Event()
        clock.on_sleep = lambda now: skip.set() if now >= 5 else None

        result = await drain.run_drain(
            600, skip=skip, live_calls=lambda: 1, clock=clock, sleep=clock.sleep
        )

        assert result.skipped is True
        assert result.cut == 1
        assert result.elapsed_s < 10

    @pytest.mark.asyncio
    async def test_it_logs_and_publishes_the_active_calls_while_it_waits(self) -> None:
        clock = _Clock()
        live = {"n": 2}
        clock.on_sleep = lambda now: live.update(n=0) if now >= 25 else None
        seen: list[float] = []
        real_sleep = clock.sleep

        async def watching(seconds: float) -> None:
            seen.append(_gauge("synthiq_drain_active_calls"))
            await real_sleep(seconds)

        with structlog.testing.capture_logs() as logs:
            await drain.run_drain(
                600, live_calls=lambda: live["n"], clock=clock, sleep=watching, log_every_s=10
            )

        events = [entry["event"] for entry in logs]
        assert events[0] == "drain_started"
        assert events.count("drain_waiting") == 2  # at 10 s and 20 s
        assert events[-1] == "drain_complete"
        assert next(e for e in logs if e["event"] == "drain_waiting")["active_calls"] == 2
        assert set(seen) == {2.0}
        assert _gauge("synthiq_drain_active_calls") == 0
        assert _gauge("synthiq_draining") == 1


class TestWebhooksAndSockets:
    @pytest.mark.asyncio
    async def test_a_live_call_survives_the_drain_and_a_new_call_is_refused(
        self, telnyx_env: dict[str, Any]
    ) -> None:
        # A call answered before SIGTERM: webhook, then its media socket.
        query = await _place_webhook(telnyx_env)
        async with ASGIWebSocketClient(
            app, f"/ws/telephony/telnyx/{telnyx_env['agent'].id}", query_string=query
        ) as ws:
            await ws.send_json(
                {"event": "start", "stream_id": "s", "start": {"call_control_id": CALL_SID}}
            )
            await ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})
            await ws.drain(deadline_s=0.3)
            assert live_sockets() == 1

            drain_task = asyncio.create_task(drain.run_drain(30, poll_s=0.05))
            await asyncio.sleep(0.2)

            # The drain is running and waiting on the call.
            assert drain.is_draining()
            assert not drain_task.done()
            assert live_sockets() == 1
            assert ws.close_code is None

            # The live call still carries audio while the drain runs.
            await ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})
            await ws.drain(deadline_s=0.2)
            assert ws.close_code is None
            assert not drain_task.done()

            # A new call is refused politely, and leaves no row.
            before = _refused("telnyx", "draining")
            response = await _telnyx_webhook_for(telnyx_env, "CAnewcall")
            assert response.status_code == 200
            document = ET.fromstring(response.text)  # noqa: S314
            assert (document.findtext("./Say") or "").strip() == DRAIN_MESSAGE
            assert document.find("./Hangup") is not None
            assert document.find(".//Stream") is None
            assert _refused("telnyx", "draining") == before + 1
            assert await _rows(telnyx_env, "CAnewcall") == []

            # The call ends on its own: only now does the drain finish.
            await ws.send_json({"event": "stop"})
            await ws.drain(deadline_s=0.5)
            result = await asyncio.wait_for(drain_task, timeout=3)

        assert result.drained is True
        assert result.cut == 0
        assert live_sockets() == 0

    @pytest.mark.asyncio
    async def test_a_call_answered_before_sigterm_can_still_open_its_socket(
        self, telnyx_env: dict[str, Any]
    ) -> None:
        """The webhook answered, SIGTERM came, then the carrier dialled the socket."""
        query = await _place_webhook(telnyx_env)
        drain.begin_drain()

        async with ASGIWebSocketClient(
            app, f"/ws/telephony/telnyx/{telnyx_env['agent'].id}", query_string=query
        ) as ws:
            await ws.send_json(
                {"event": "start", "stream_id": "s", "start": {"call_control_id": CALL_SID}}
            )
            await ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})
            await ws.drain(deadline_s=0.3)
            assert ws.accepted
            assert ws.close_code is None
            assert live_sockets() == 1
            await ws.send_json({"event": "stop"})
            await ws.drain(deadline_s=0.3)

        assert _FakeRealtimeSession.opened >= 1

    @pytest.mark.asyncio
    async def test_the_twilio_webhook_is_refused_too(self, twilio_ready: dict[str, Any]) -> None:
        from tests.websocket.test_call_admission import _twilio_webhook

        # Reached through the same fixtures as the cap tests.
        drain.begin_drain()
        before = _refused("twilio", "draining")
        response = await _twilio_webhook()
        assert response.status_code == 200
        assert DRAIN_MESSAGE in response.text
        assert "<Hangup/>" in response.text
        assert "Stream" not in response.text
        assert _refused("twilio", "draining") == before + 1

    @pytest.mark.asyncio
    async def test_readiness_turns_503_while_draining_and_liveness_stays_up(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            drain.begin_drain()
            ready = await client.get("/health/ready")
            live = await client.get("/health/live")
            plain = await client.get("/health")

        assert ready.status_code == 503
        assert ready.json() == {"status": "not_ready", "reason": "draining"}
        assert live.status_code == 200
        assert plain.status_code == 200

    @pytest.mark.asyncio
    async def test_readiness_is_unchanged_when_not_draining(self) -> None:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            ready = await client.get("/health/ready")
        assert ready.json().get("reason") != "draining"

    @pytest.mark.asyncio
    async def test_the_campaign_worker_dials_nothing_while_draining(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.services import campaign_worker

        def no_database() -> None:
            raise AssertionError("the campaign worker touched the database while draining")

        monkeypatch.setattr(campaign_worker, "AsyncSessionLocal", no_database)
        drain.begin_drain()
        await campaign_worker.CampaignWorker("http://base")._process_campaigns()


async def _telnyx_webhook_for(env: dict[str, Any], call_sid: str) -> Any:
    body = (
        f"CallSid={call_sid}&AccountSid=acct&From=%2B447700900123"
        f"&To={_telnyx_tests.AGENT_NUMBER.replace('+', '%2B')}"
        "&CallStatus=ringing&Direction=inbound"
    ).encode()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://voice.example.com"
    ) as client:
        return await client.post(
            "/webhooks/telnyx/voice",
            content=body,
            headers={"content-type": "application/x-www-form-urlencoded", **env["sign"](body)},
        )


# --------------------------------------------------------------------------
# DrainingServer: a real uvicorn server on loopback, signalled like gunicorn does.
# --------------------------------------------------------------------------
def _call_app() -> FastAPI:
    """A stand-in for the voice app: one websocket per call, one plain endpoint."""
    fake = FastAPI()

    @fake.websocket("/call")
    async def call(websocket: WebSocket) -> None:
        await websocket.accept()
        slot = SocketSlot()
        slot.acquire()
        try:
            while True:
                text = await websocket.receive_text()
                await websocket.send_text(f"heard:{text}")
        except Exception:
            return
        finally:
            slot.release()

    @fake.get("/hello")
    async def hello() -> dict[str, bool]:
        return {"draining": drain.is_draining()}

    return fake


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Served:
    def __init__(self, drain_timeout_s: float, monkeypatch: pytest.MonkeyPatch) -> None:
        self.port = _free_port()
        self.server = DrainingServer(
            config=Config(_call_app(), host="127.0.0.1", port=self.port, log_level="warning"),
            drain_timeout_s=drain_timeout_s,
        )
        # uvicorn re-raises a captured SIGTERM when it exits, which would kill pytest.
        monkeypatch.setattr("uvicorn.server.signal.raise_signal", lambda _sig: None)
        self.task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        self.task = asyncio.create_task(self.server.serve())
        for _ in range(100):
            if self.server.started:
                return self
            await asyncio.sleep(0.05)
        raise AssertionError("uvicorn did not start")

    async def __aexit__(self, *exc: object) -> None:
        assert self.task is not None
        self.server.should_exit = True
        self.server.force_exit = True
        await asyncio.wait_for(self.task, timeout=5)

    def sigterm(self) -> None:
        self.server.handle_exit(signal.SIGTERM, None)


class TestDrainingServer:
    @pytest.mark.asyncio
    async def test_sigterm_leaves_a_live_call_up_until_it_ends_then_exits(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with _Served(drain_timeout_s=30, monkeypatch=monkeypatch) as served:
            async with websockets.connect(f"ws://127.0.0.1:{served.port}/call") as call:
                await call.send("one")
                assert await call.recv() == "heard:one"
                assert live_sockets() == 1

                served.sigterm()
                await asyncio.sleep(0.5)

                # Draining, not exiting: the call still works, the port still answers.
                assert drain.is_draining()
                assert served.server.should_exit is False
                await call.send("two")
                assert await call.recv() == "heard:two"
                async with httpx.AsyncClient() as http:
                    reply = await http.get(f"http://127.0.0.1:{served.port}/hello")
                assert reply.json() == {"draining": True}

            # The caller hangs up; the drain sees zero and the server shuts down.
            assert served.task is not None
            await asyncio.wait_for(served.task, timeout=5)
            assert served.server.should_exit is True

    @pytest.mark.asyncio
    async def test_a_call_that_never_ends_is_cut_when_the_drain_runs_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with _Served(drain_timeout_s=1.5, monkeypatch=monkeypatch) as served:  # noqa: SIM117 - the inner connection needs served.port
            async with websockets.connect(f"ws://127.0.0.1:{served.port}/call") as call:
                await call.send("hello")
                assert await call.recv() == "heard:hello"
                served.sigterm()
                await asyncio.sleep(0.5)
                assert served.server.should_exit is False

                assert served.task is not None
                await asyncio.wait_for(served.task, timeout=8)
                assert served.server.should_exit is True
                with pytest.raises(websockets.ConnectionClosed):
                    await call.recv()

    @pytest.mark.asyncio
    async def test_a_second_sigterm_ends_the_wait(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _Served(drain_timeout_s=600, monkeypatch=monkeypatch) as served:  # noqa: SIM117 - the inner connection needs served.port
            async with websockets.connect(f"ws://127.0.0.1:{served.port}/call") as call:
                await call.send("hello")
                assert await call.recv() == "heard:hello"
                served.sigterm()
                await asyncio.sleep(0.3)
                assert served.server.should_exit is False
                served.sigterm()
                assert served.task is not None
                await asyncio.wait_for(served.task, timeout=8)

    @pytest.mark.asyncio
    async def test_a_zero_drain_is_todays_behaviour_and_exits_at_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async with _Served(drain_timeout_s=0, monkeypatch=monkeypatch) as served:  # noqa: SIM117 - the inner connection needs served.port
            async with websockets.connect(f"ws://127.0.0.1:{served.port}/call") as call:
                await call.send("hello")
                assert await call.recv() == "heard:hello"
                served.sigterm()
                assert served.server.should_exit is True
                assert not drain.is_draining()
                assert served.task is not None
                await asyncio.wait_for(served.task, timeout=8)

    @pytest.mark.asyncio
    async def test_sigint_is_not_drained(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async with _Served(drain_timeout_s=600, monkeypatch=monkeypatch) as served:
            served.server.handle_exit(signal.SIGINT, None)
            assert served.server.should_exit is True
            assert not drain.is_draining()
            assert served.task is not None
            await asyncio.wait_for(served.task, timeout=8)
