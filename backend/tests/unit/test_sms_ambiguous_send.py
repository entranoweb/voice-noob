"""A send whose outcome is unknown keeps its slot and is never reported as success.

If the request left us and the answer never came back (a read timeout, a dropped
connection), the provider may have accepted the text. Giving the slot back would
let repeated timeouts send more texts than the per-call cap. A request that
provably never left (connect failure) or was rejected (4xx) still gives it back.
"""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.call_context import CallContext, load_call_context
from app.services.tools.sms_tools import TelnyxSMSTools, TwilioSMSTools

CALLER = "+15550001111"
TWILIO_BASE = f"{TwilioSMSTools.BASE_URL}/Accounts/ACtest"

pytestmark = pytest.mark.asyncio


def _ctx() -> CallContext:
    return CallContext(
        provider="twilio", call_id="CAamb", direction="inbound", caller_number=CALLER
    )


def _twilio(handler: Callable[[httpx.Request], httpx.Response]) -> TwilioSMSTools:
    tools = TwilioSMSTools("ACtest", "secret", "+15550100000")
    tools._client = httpx.AsyncClient(base_url=TWILIO_BASE, transport=httpx.MockTransport(handler))
    return tools


def _telnyx(handler: Callable[[httpx.Request], httpx.Response]) -> TelnyxSMSTools:
    tools = TelnyxSMSTools("key", "+15550100000")
    tools._client = httpx.AsyncClient(
        base_url=TelnyxSMSTools.BASE_URL, transport=httpx.MockTransport(handler)
    )
    return tools


def _raising(exc: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc

    return handler


UNKNOWN = [
    httpx.ReadTimeout("slow"),
    httpx.ReadError("reset"),
    httpx.RemoteProtocolError("closed mid-reply"),
    httpx.WriteTimeout("stalled"),
]
NEVER_SENT = [
    httpx.ConnectError("down"),
    httpx.ConnectTimeout("no route"),
    httpx.PoolTimeout("busy"),
]


@pytest.mark.parametrize("exc", UNKNOWN, ids=lambda e: type(e).__name__)
@pytest.mark.parametrize("provider", ["twilio", "telnyx"])
async def test_an_unknown_outcome_keeps_the_slot_and_says_not_confirmed(
    provider: str, exc: Exception
) -> None:
    ctx = _ctx()
    tools = _twilio(_raising(exc)) if provider == "twilio" else _telnyx(_raising(exc))

    result = await tools.execute_tool(f"{provider}_send_sms", {"body": "x"}, ctx)

    assert result["success"] is False
    assert result["error_code"] == "unconfirmed"
    assert "confirm" in result["error"]
    assert "may still arrive" in result["error"]
    assert ctx.sms_sent == 1


async def test_repeated_timeouts_cannot_exceed_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMS_MAX_PER_CALL", 2)
    ctx = _ctx()
    attempts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("slow")

    tools = _twilio(handler)

    results = [await tools.execute_tool("twilio_send_sms", {"body": "x"}, ctx) for _ in range(5)]

    assert len(attempts) == 2  # the provider was asked at most the cap's worth
    assert all(r["success"] is False for r in results)
    assert "most text messages" in results[2]["error"]


@pytest.mark.parametrize("exc", NEVER_SENT, ids=lambda e: type(e).__name__)
async def test_a_request_that_never_left_gives_the_slot_back(exc: Exception) -> None:
    ctx = _ctx()

    result = await _twilio(_raising(exc)).execute_tool("twilio_send_sms", {"body": "x"}, ctx)

    assert result["success"] is False
    assert result.get("error_code") != "unconfirmed"
    assert ctx.sms_sent == 0


@pytest.mark.parametrize("status", [500, 502, 504])
async def test_a_server_error_after_the_send_keeps_the_slot(status: int) -> None:
    ctx = _ctx()
    tools = _twilio(lambda _: httpx.Response(status, text="boom"))

    result = await tools.execute_tool("twilio_send_sms", {"body": "x"}, ctx)

    assert result["success"] is False
    assert result["error_code"] == "unconfirmed"
    assert ctx.sms_sent == 1


@pytest.mark.parametrize("status", [400, 401, 429, 503])
async def test_a_clean_rejection_gives_the_slot_back(status: int) -> None:
    ctx = _ctx()
    tools = _twilio(lambda _: httpx.Response(status, json={"code": 1}))

    result = await tools.execute_tool("twilio_send_sms", {"body": "x"}, ctx)

    assert result["success"] is False
    assert ctx.sms_sent == 0


async def test_a_cancelled_send_keeps_the_slot() -> None:
    import asyncio

    ctx = _ctx()
    tools = _twilio(_raising(asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await tools.execute_tool("twilio_send_sms", {"body": "x"}, ctx)

    assert ctx.sms_sent == 1


async def test_context_is_not_loaded_from_another_providers_record(
    test_session: AsyncSession,
    create_test_call_record: Any,
    create_test_user: Any,
    create_test_agent: Any,
) -> None:
    user = await create_test_user()
    agent_id = (await create_test_agent(user.id)).id
    await create_test_call_record(
        agent_id=agent_id, provider="twilio", provider_call_id="CAsame", from_number=CALLER
    )

    wrong = await load_call_context(
        test_session, provider="telnyx", call_id="CAsame", agent_id=agent_id
    )
    right = await load_call_context(
        test_session, provider="twilio", call_id="CAsame", agent_id=agent_id
    )

    assert wrong is None
    assert right is not None
    assert right.provider == "twilio"
