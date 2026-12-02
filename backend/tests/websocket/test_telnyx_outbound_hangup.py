"""An outbound Telnyx call that we end is ended at the carrier, not just on our socket.

Closing the media websocket only ends the ``<Connect>``; whether the PSTN leg
then drops depends on the TeXML document's trailing ``<Hangup/>`` being
honoured, which has never been exercised against the carrier. So when our side
ends an outbound call (the agent, the max duration, a bridge failure) we also
update the call over the TeXML REST API with ``Status=completed``. When the
caller hung up there is nothing to end. A failing hang-up request is logged and
counted and never fails the teardown.

No network: the service's HTTP client is a MockTransport.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import parse_qsl, urlencode

import httpx
import pytest
from sqlalchemy import select

from app.api import telephony_ws
from app.core.auth import user_id_to_uuid
from app.core.config import settings
from app.main import app
from app.models.call_record import CallRecord
from app.models.user_settings import UserSettings
from app.services.telephony.telnyx_service import TelnyxService
from tests.websocket.asgi_ws import ASGIWebSocketClient
from tests.websocket.test_call_bridge_teardown import (
    _closed_within,
    _LiveSession,
    _session,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)
from tests.websocket.test_telnyx_inbound_call import CALL_SID as TELNYX_CALL_SID
from tests.websocket.test_telnyx_inbound_call import ULAW_FRAME, _place_webhook

ACCOUNT = "11111111-1111-1111-1111-111111111111"
APPLICATION = "2222222222222222222"


class _Carrier:
    """Every request any Telnyx service sends, and what the carrier answers."""

    def __init__(self) -> None:
        self.seen: list[httpx.Request] = []
        self.answer = httpx.Response(200, json={"status": "completed"})

    def hangups(self) -> list[httpx.Request]:
        return [r for r in self.seen if r.url.path.startswith("/v2/texml/Accounts/")]


@pytest.fixture
def carrier(monkeypatch: pytest.MonkeyPatch) -> _Carrier:
    fake = _Carrier()

    async def _client(self: TelnyxService) -> httpx.AsyncClient:
        def handler(request: httpx.Request) -> httpx.Response:
            fake.seen.append(request)
            return fake.answer

        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url="https://api.telnyx.com/v2", transport=httpx.MockTransport(handler)
            )
        return self._http_client

    monkeypatch.setattr(TelnyxService, "_get_http_client", _client)
    return fake


@pytest.fixture(autouse=True)
async def _telnyx_credentials(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
) -> None:
    """The agent's owner has a Telnyx key; the account and app ids are global."""
    monkeypatch.setattr(settings, "TELNYX_ACCOUNT_SID", ACCOUNT)
    monkeypatch.setattr(settings, "TELNYX_TEXML_APPLICATION_ID", APPLICATION)
    agent = inbound_call_env["agent"]
    async with inbound_call_env["session_maker"]() as session:
        session.add(
            UserSettings(
                user_id=user_id_to_uuid(agent.user_id),
                workspace_id=None,
                telnyx_api_key="test-key",
            )
        )
        await session.commit()


class _Stream:
    """One outbound (or inbound) Telnyx stream, opened the way the carrier opens it."""

    def __init__(self, env: dict[str, Any], direction: str) -> None:
        self.env = env
        self.direction = direction

    async def __aenter__(self) -> ASGIWebSocketClient:
        query = dict(parse_qsl(await _place_webhook(self.env)))
        query["direction"] = self.direction
        self.ws = ASGIWebSocketClient(
            app,
            f"/ws/telephony/telnyx/{self.env['agent'].id}",
            query_string=urlencode(query),
        )
        await self.ws.__aenter__()
        await self.ws.send_json(
            {"event": "start", "stream_id": "s-1", "start": {"call_control_id": TELNYX_CALL_SID}}
        )
        await self.ws.send_json({"event": "media", "media": {"payload": ULAW_FRAME}})
        return self.ws

    async def __aexit__(self, *_: object) -> None:
        await self.ws.__aexit__(None, None, None)


@pytest.fixture(autouse=True)
def _live_model(monkeypatch: pytest.MonkeyPatch, registry: Any) -> None:  # noqa: F811
    monkeypatch.setattr(telephony_ws, "GPTRealtimeSession", _LiveSession)
    _LiveSession.instances = []
    _LiveSession.fail_on_enter = False
    _LiveSession.enter_error = None
    _LiveSession.enter_delay_s = 0.0
    _LiveSession.tool_gate = None
    _LiveSession.tool_seconds = 0.0


async def _settle() -> None:
    await asyncio.sleep(0.1)


@pytest.mark.asyncio
async def test_max_duration_on_an_outbound_call_hangs_up_at_the_carrier(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
    limits: None,  # noqa: F811
    carrier: _Carrier,
) -> None:
    monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 0.3)
    async with _Stream(inbound_call_env, "outbound") as ws:
        await ws.drain(deadline_s=2.0)
        await _closed_within(_session(), 2.0)
    await _settle()

    hangups = carrier.hangups()
    assert len(hangups) == 1, [str(r.url) for r in carrier.seen]
    assert hangups[0].method == "POST"
    assert hangups[0].url.path == f"/v2/texml/Accounts/{ACCOUNT}/Calls/{TELNYX_CALL_SID}"
    assert json.loads(hangups[0].content) == {"Status": "completed"}


@pytest.mark.asyncio
async def test_a_bridge_failure_on_an_outbound_call_hangs_up_at_the_carrier(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
    limits: None,  # noqa: F811
    carrier: _Carrier,
) -> None:
    monkeypatch.setattr(settings, "REALTIME_SESSION_READY_TIMEOUT_S", 0.3)
    async with _Stream(inbound_call_env, "outbound") as ws:
        await ws.drain(deadline_s=2.0)
        await _closed_within(_session(), 2.0)
    await _settle()

    assert len(carrier.hangups()) == 1


@pytest.mark.asyncio
async def test_the_caller_hanging_up_sends_no_hangup(
    inbound_call_env: dict[str, Any],  # noqa: F811
    limits: None,  # noqa: F811
    carrier: _Carrier,
) -> None:
    async with _Stream(inbound_call_env, "outbound") as ws:
        await ws.send_json({"event": "stop"})
        await ws.drain(deadline_s=1.0)
        await _closed_within(_session(), 2.0)
    await _settle()

    assert carrier.hangups() == []


@pytest.mark.asyncio
async def test_an_inbound_call_sends_no_api_hangup(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
    limits: None,  # noqa: F811
    carrier: _Carrier,
) -> None:
    """Inbound: the answer document's own ``<Hangup/>`` follows the stream."""
    monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 0.3)
    async with _Stream(inbound_call_env, "inbound") as ws:
        await ws.drain(deadline_s=2.0)
        await _closed_within(_session(), 2.0)
    await _settle()

    assert carrier.hangups() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500, json={"errors": []}), httpx.Response(404, json={})],
    ids=["carrier-error", "already-gone"],
)
async def test_a_hangup_that_fails_or_finds_the_call_gone_does_not_fail_the_teardown(
    monkeypatch: pytest.MonkeyPatch,
    inbound_call_env: dict[str, Any],  # noqa: F811
    limits: None,  # noqa: F811
    carrier: _Carrier,
    answer: httpx.Response,
) -> None:
    carrier.answer = answer
    monkeypatch.setattr(settings, "CALL_MAX_DURATION_S", 0.3)
    async with _Stream(inbound_call_env, "outbound") as ws:
        await ws.drain(deadline_s=2.0)
        await _closed_within(_session(), 2.0)
    await _settle()

    assert len(carrier.hangups()) == 1
    async with inbound_call_env["session_maker"]() as session:
        row = (
            await session.execute(
                select(CallRecord).where(CallRecord.provider_call_id == TELNYX_CALL_SID)
            )
        ).scalar_one()
    assert row.ended_at is not None, "the row must still be closed"
