"""Texts go to the verified caller only, a few per call, and only when sent.

The recipient comes from ``CallContext`` (built by the server from the signed
webhook's call record), never from the model's arguments. No network: the
providers are ``httpx.MockTransport``.
"""

import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.call_context import (
    CallContext,
    load_call_context,
    normalise_phone,
    same_phone,
)
from app.services.tools.registry import ToolRegistry
from app.services.tools.sms_tools import TelnyxSMSTools, TwilioSMSTools

CALLER = "+15550001111"
OTHER = "+15550002222"
TWILIO_BASE = f"{TwilioSMSTools.BASE_URL}/Accounts/ACtest"


def _ctx(number: str | None = CALLER, direction: str = "inbound") -> CallContext:
    return CallContext(
        provider="twilio", call_id="CAtest", direction=direction, caller_number=number
    )


class Recorder:
    """A fake provider: records what it was asked to send."""

    def __init__(self, status: int = 201, body: Any = None) -> None:
        self.sent: list[httpx.Request] = []
        self.status = status
        self.body = body

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        if self.body is not None:
            return httpx.Response(self.status, json=self.body)
        return httpx.Response(self.status, text="not json")


TWILIO_OK = {"sid": "SM1", "to": CALLER, "from": "+15550100000", "status": "queued"}
TELNYX_OK = {
    "data": {
        "id": "m1",
        "to": [{"phone_number": CALLER, "status": "queued"}],
        "from": {"phone_number": "+15550100000"},
    }
}


def _twilio(rec: Callable[[httpx.Request], httpx.Response]) -> TwilioSMSTools:
    tools = TwilioSMSTools("ACtest", "secret", "+15550100000")
    tools._client = httpx.AsyncClient(base_url=TWILIO_BASE, transport=httpx.MockTransport(rec))
    return tools


def _telnyx(rec: Callable[[httpx.Request], httpx.Response]) -> TelnyxSMSTools:
    tools = TelnyxSMSTools("key", "+15550100000")
    tools._client = httpx.AsyncClient(
        base_url=TelnyxSMSTools.BASE_URL, transport=httpx.MockTransport(rec)
    )
    return tools


def test_tool_schemas_do_not_offer_a_recipient() -> None:
    for defs in (TwilioSMSTools.get_tool_definitions(), TelnyxSMSTools.get_tool_definitions()):
        send = defs[0]["function"]["parameters"]
        assert "to" not in send["properties"]
        assert send["required"] == ["body"]


async def test_twilio_sends_to_the_caller_with_no_recipient_argument() -> None:
    rec = Recorder(201, TWILIO_OK)
    result = await _twilio(rec).execute_tool("twilio_send_sms", {"body": "hi"}, _ctx())
    assert result["success"] is True
    assert len(rec.sent) == 1
    assert b"To=%2B15550001111" in rec.sent[0].content


async def test_telnyx_sends_to_the_caller_with_no_recipient_argument() -> None:
    rec = Recorder(200, TELNYX_OK)
    result = await _telnyx(rec).execute_tool("telnyx_send_sms", {"body": "hi"}, _ctx())
    assert result["success"] is True
    assert b'"to":"+15550001111"' in rec.sent[0].content.replace(b" ", b"")


@pytest.mark.parametrize("provider", ["twilio", "telnyx"])
async def test_a_recipient_the_model_names_is_refused_and_nothing_is_sent(provider: str) -> None:
    rec = Recorder(201, TWILIO_OK)
    tools: Any = _twilio(rec) if provider == "twilio" else _telnyx(rec)
    ctx = _ctx()
    result = await tools.execute_tool(f"{provider}_send_sms", {"to": OTHER, "body": "x"}, ctx)
    assert result["success"] is False
    assert rec.sent == []
    assert ctx.sms_sent == 0


async def test_the_callers_own_number_as_argument_is_accepted_in_any_format() -> None:
    rec = Recorder(201, TWILIO_OK)
    result = await _twilio(rec).execute_tool(
        "twilio_send_sms", {"to": "+1 (555) 000-1111", "body": "x"}, _ctx()
    )
    assert result["success"] is True
    assert b"To=%2B15550001111" in rec.sent[0].content


@pytest.mark.parametrize("ctx", [None, _ctx(None)], ids=["no_context", "withheld_caller_id"])
async def test_no_verified_caller_number_means_no_text(ctx: CallContext | None) -> None:
    rec = Recorder(201, TWILIO_OK)
    result = await _twilio(rec).execute_tool("twilio_send_sms", {"body": "x"}, ctx)
    assert result["success"] is False
    assert rec.sent == []


async def test_per_call_cap_refuses_plainly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SMS_MAX_PER_CALL", 2)
    rec = Recorder(201, TWILIO_OK)
    tools, ctx = _twilio(rec), _ctx()
    results = [await tools.execute_tool("twilio_send_sms", {"body": "x"}, ctx) for _ in range(3)]
    assert [r["success"] for r in results] == [True, True, False]
    assert len(rec.sent) == 2
    assert "most text messages" in results[2]["error"]


async def test_cap_is_shared_by_both_providers_on_one_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "SMS_MAX_PER_CALL", 1)
    ctx = _ctx()
    first = await _twilio(Recorder(201, TWILIO_OK)).execute_tool(
        "twilio_send_sms", {"body": "x"}, ctx
    )
    rec = Recorder(200, TELNYX_OK)
    second = await _telnyx(rec).execute_tool("telnyx_send_sms", {"body": "x"}, ctx)
    assert first["success"] is True
    assert second["success"] is False
    assert rec.sent == []


async def test_a_refused_send_is_not_success_and_keeps_the_allowance() -> None:
    ctx = _ctx()
    rec = Recorder(400, {"code": 30008})
    result = await _twilio(rec).execute_tool("twilio_send_sms", {"body": "x"}, ctx)
    assert result["success"] is False
    assert ctx.sms_sent == 0


async def test_a_transport_error_is_not_success_and_keeps_the_allowance() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    ctx = _ctx()
    result = await _twilio(boom).execute_tool("twilio_send_sms", {"body": "x"}, ctx)
    assert result["success"] is False
    assert ctx.sms_sent == 0


async def test_an_accepted_send_with_an_unreadable_reply_still_counts() -> None:
    ctx = _ctx()
    rec = Recorder(201, None)  # 201 with a body that is not JSON
    result = await _twilio(rec).execute_tool("twilio_send_sms", {"body": "x"}, ctx)
    assert result["success"] is True
    assert ctx.sms_sent == 1


@pytest.mark.parametrize("body", [None, "", "   ", 5, "x" * 1601])
async def test_bad_bodies_are_refused_without_a_send(body: Any) -> None:
    rec = Recorder(201, TWILIO_OK)
    ctx = _ctx()
    result = await _twilio(rec).execute_tool("twilio_send_sms", {"body": body}, ctx)
    assert result["success"] is False
    assert rec.sent == []
    assert ctx.sms_sent == 0


async def test_registry_passes_the_server_side_context_to_the_sms_tool(
    test_session: AsyncSession,
) -> None:
    rec = Recorder(201, TWILIO_OK)
    registry = ToolRegistry(
        test_session,
        1,
        integrations={
            "twilio-sms": {
                "account_sid": "ACtest",
                "auth_token": "s",
                "from_number": "+15550100000",
            }
        },
    )
    registry._twilio_sms_tools = _twilio(rec)

    refused = await registry.execute_tool("twilio_send_sms", {"body": "x"})
    assert refused["success"] is False
    assert rec.sent == []

    registry.set_call_context(_ctx())
    sent = await registry.execute_tool("twilio_send_sms", {"to": OTHER, "body": "x"})
    assert sent["success"] is False
    assert rec.sent == []
    sent = await registry.execute_tool("twilio_send_sms", {"body": "x"})
    assert sent["success"] is True
    assert len(rec.sent) == 1


def test_phone_helpers() -> None:
    assert normalise_phone("+1 (555) 000-1111") == CALLER
    for bad in (None, "", "anonymous", "5550001111", "+0123", "+1555", "+1" + "5" * 15):
        assert normalise_phone(bad) is None
    assert same_phone("+1 555 000 1111", CALLER)
    assert not same_phone(CALLER, OTHER)
    assert not same_phone("anonymous", "anonymous")


async def test_context_comes_from_the_call_record(
    test_session: AsyncSession,
    create_test_call_record: Any,
    create_test_user: Any,
    create_test_agent: Any,
) -> None:
    user = await create_test_user()
    agent_id = (await create_test_agent(user.id)).id
    await create_test_call_record(
        agent_id=agent_id, provider_call_id="CAin", from_number=CALLER, to_number=OTHER
    )
    await create_test_call_record(
        agent_id=agent_id,
        provider_call_id="CAout",
        direction="outbound",
        from_number=OTHER,
        to_number=CALLER,
    )
    await create_test_call_record(
        agent_id=agent_id, provider_call_id="CAanon", from_number="anonymous"
    )

    inbound = await load_call_context(
        test_session, provider="twilio", call_id="CAin", agent_id=agent_id
    )
    outbound = await load_call_context(
        test_session, provider="twilio", call_id="CAout", agent_id=agent_id
    )
    anonymous = await load_call_context(
        test_session, provider="twilio", call_id="CAanon", agent_id=agent_id
    )
    assert inbound is not None
    assert inbound.caller_number == CALLER
    assert outbound is not None
    assert outbound.caller_number == CALLER
    assert anonymous is not None
    assert anonymous.caller_number is None


async def test_another_agents_call_gives_no_context(
    test_session: AsyncSession,
    create_test_call_record: Any,
    create_test_user: Any,
    create_test_agent: Any,
) -> None:
    user = await create_test_user()
    agent_id = (await create_test_agent(user.id)).id
    await create_test_call_record(agent_id=agent_id, provider_call_id="CAx")
    assert (
        await load_call_context(
            test_session, provider="twilio", call_id="CAx", agent_id=uuid.uuid4()
        )
        is None
    )


async def test_stream_binds_the_session_to_the_record_and_fails_closed(
    test_session: AsyncSession,
    create_test_call_record: Any,
    create_test_user: Any,
    create_test_agent: Any,
) -> None:
    import structlog

    from app.api.telephony_ws import _bind_call_context

    class FakeSession:
        call_context: CallContext | None = None

        def set_call_context(self, ctx: CallContext | None) -> None:
            self.call_context = ctx

    user = await create_test_user()
    agent_id = (await create_test_agent(user.id)).id
    await create_test_call_record(agent_id=agent_id, provider_call_id="CAws", from_number=CALLER)
    log = structlog.get_logger()

    bound = FakeSession()
    await _bind_call_context(
        bound,  # type: ignore[arg-type]
        test_session,
        provider="twilio",
        call_id="CAws",
        agent_id=agent_id,
        log=log,
    )
    assert bound.call_context is not None
    assert bound.call_context.caller_number == CALLER

    unknown = FakeSession()
    await _bind_call_context(
        unknown,  # type: ignore[arg-type]
        test_session,
        provider="twilio",
        call_id="CAnone",
        agent_id=agent_id,
        log=log,
    )
    assert unknown.call_context is None
