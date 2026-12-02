"""An agent that is switched off is not dialled, and not answered into silence.

Before: ``POST /calls`` dialled an inactive agent; the answer webhooks returned a
``<Stream>`` and the stream door closed 4003, so the person called heard silence
and the row stayed ``ringing``. Carrier clients here are fakes; nothing is dialled.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update

from app.api import telephony
from app.core.call_ref import mint_call_ref
from app.models.agent import Agent
from app.models.call_record import CallDirection, CallRecord
from app.models.campaign import Campaign, CampaignContact
from app.models.contact import Contact
from app.models.workspace import Workspace
from app.services.telephony.base import CallInfo
from app.services.telephony.base import CallStatus as CarrierStatus
from tests.websocket.test_webhook_replay import (
    AGENT_NUMBER,
    CALLER_NUMBER,
    _client,
    _form,
    _telnyx_headers,
    _twilio_headers,
)
from tests.websocket.test_webhook_replay import env as env  # noqa: PLC0414

SID = "v3:outbound-inactive"


async def _deactivate(env: dict[str, Any]) -> None:
    async with env["session_maker"]() as session:
        await session.execute(
            update(Agent).where(Agent.id == uuid.UUID(env["agent_id"])).values(is_active=False)
        )
        await session.commit()


async def _seed_row(env: dict[str, Any], provider: str, call_id: str) -> uuid.UUID:
    async with env["session_maker"]() as session:
        record = CallRecord(
            user_id=uuid.uuid4(),
            provider=provider,
            provider_call_id=call_id,
            agent_id=uuid.UUID(env["agent_id"]),
            direction=CallDirection.OUTBOUND.value,
            status="ringing",
            from_number=AGENT_NUMBER,
            to_number=CALLER_NUMBER,
        )
        session.add(record)
        await session.commit()
        return record.id


async def _row(env: dict[str, Any], record_id: uuid.UUID) -> CallRecord:
    async with env["session_maker"]() as session:
        return (
            await session.execute(select(CallRecord).where(CallRecord.id == record_id))
        ).scalar_one()


def _assert_spoken_hangup(text: str) -> None:
    assert "<Stream" not in text
    assert "token=" not in text
    assert "<Say>" in text
    assert "<Hangup/>" in text


@pytest.mark.asyncio
async def test_initiate_call_refuses_inactive_agent_before_dialling(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    await _deactivate(env)
    async with env["session_maker"]() as session:
        user_id = (await session.get(Agent, uuid.UUID(env["agent_id"]))).user_id  # type: ignore[union-attr]
        workspace = Workspace(id=uuid.uuid4(), name="w", user_id=user_id, settings={})
        session.add(workspace)
        await session.commit()
    telnyx = MagicMock()
    telnyx.initiate_call = AsyncMock(
        return_value=CallInfo(call_id="", status=CarrierStatus.INITIATED)
    )
    reserve = AsyncMock()
    monkeypatch.setattr(telephony, "get_telnyx_service", AsyncMock(return_value=telnyx))
    monkeypatch.setattr(telephony, "get_twilio_service", AsyncMock(return_value=None))
    monkeypatch.setattr(telephony, "_reserve_workspace_line", reserve)
    dial = getattr(telephony.initiate_call, "__wrapped__", telephony.initiate_call)

    body = telephony.InitiateCallRequest(
        agent_id=env["agent_id"], to_number="+447700900123", from_number="+447700900002"
    )
    async with env["session_maker"]() as db:
        with pytest.raises(HTTPException) as refused:
            await dial(
                call_request=body,
                request=MagicMock(),
                current_user=MagicMock(id=user_id),
                db=db,
                workspace_id=str(workspace.id),
            )
        rows = await db.scalar(select(func.count()).select_from(CallRecord))

    assert refused.value.status_code == 409
    assert "inactive" in refused.value.detail
    assert telnyx.initiate_call.await_count == 0
    reserve.assert_not_awaited()
    assert rows == 0


@pytest.mark.asyncio
async def test_telnyx_answer_for_deactivated_agent_says_goodbye_and_ends_row(
    env: dict[str, Any],
) -> None:
    record_id = await _seed_row(env, "telnyx", SID)
    await _deactivate(env)
    body = _form({"CallSid": SID})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}",
            content=body,
            headers=_telnyx_headers(env, body),
        )

    assert response.status_code == 200
    _assert_spoken_hangup(response.text)
    row = await _row(env, record_id)
    assert row.status == "failed"
    assert row.ended_at is not None
    assert row.termination_reason == "agent_inactive"


@pytest.mark.asyncio
async def test_twilio_answer_for_deactivated_agent_says_goodbye_and_ends_row(
    env: dict[str, Any],
) -> None:
    record_id = await _seed_row(env, "twilio", "CAoutboundinactive")
    await _deactivate(env)
    params = {"CallSid": "CAoutboundinactive"}
    path = "/webhooks/twilio/answer"
    async with _client() as client:
        response = await client.post(
            f"{path}?agent_id={env['agent_id']}",
            content=_form(params),
            headers=_twilio_headers(f"{path}?agent_id={env['agent_id']}", params),
        )

    assert response.status_code == 200
    _assert_spoken_hangup(response.text)
    row = await _row(env, record_id)
    assert row.status == "failed"
    assert row.ended_at is not None
    assert row.termination_reason == "agent_inactive"


@pytest.mark.asyncio
async def test_answer_for_deactivated_agent_releases_the_campaign_contact(
    env: dict[str, Any],
) -> None:
    """A campaign contact must leave CALLING when its call is refused here, not
    wait for the stale sweeper."""
    async with env["session_maker"]() as session:
        user_id = (await session.get(Agent, uuid.UUID(env["agent_id"]))).user_id  # type: ignore[union-attr]
        workspace = Workspace(id=uuid.uuid4(), name="w", user_id=user_id, settings={})
        session.add(workspace)
        await session.flush()
        campaign = Campaign(
            id=uuid.uuid4(),
            user_id=uuid.uuid4(),
            workspace_id=workspace.id,
            agent_id=uuid.UUID(env["agent_id"]),
            name="c",
            status="running",
            from_phone_number=AGENT_NUMBER,
            max_attempts_per_contact=1,
        )
        contact = Contact(user_id=user_id, first_name="n", phone_number=CALLER_NUMBER)
        session.add_all([campaign, contact])
        await session.flush()
        cc = CampaignContact(
            campaign_id=campaign.id, contact_id=contact.id, status="calling", attempts=1
        )
        session.add(cc)
        await session.flush()
        record = CallRecord(
            user_id=uuid.uuid4(),
            provider="telnyx",
            provider_call_id=SID,
            agent_id=uuid.UUID(env["agent_id"]),
            campaign_contact_id=cc.id,
            direction=CallDirection.OUTBOUND.value,
            status="ringing",
            from_number=AGENT_NUMBER,
            to_number=CALLER_NUMBER,
        )
        session.add(record)
        await session.commit()
        cc_id, record_id = cc.id, record.id
    await _deactivate(env)

    body = _form({"CallSid": SID})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}",
            content=body,
            headers=_telnyx_headers(env, body),
        )

    assert response.status_code == 200
    _assert_spoken_hangup(response.text)
    async with env["session_maker"]() as session:
        refreshed = await session.get(CampaignContact, cc_id)
    assert refreshed is not None
    assert refreshed.status == "failed"
    assert refreshed.last_call_id == record_id


@pytest.mark.asyncio
async def test_telnyx_answer_binds_the_carrier_id_then_refuses(env: dict[str, Any]) -> None:
    """The row is written with no carrier id and a call_ref; the refusal must
    find it by the id the answer just bound, so the row ends rather than stays
    ``initiated`` with a NULL id."""
    async with env["session_maker"]() as session:
        record = CallRecord(
            user_id=uuid.uuid4(),
            provider="telnyx",
            provider_call_id=None,
            agent_id=uuid.UUID(env["agent_id"]),
            direction=CallDirection.OUTBOUND.value,
            status="initiated",
            from_number=AGENT_NUMBER,
            to_number=CALLER_NUMBER,
        )
        session.add(record)
        await session.commit()
        record_id = record.id
    await _deactivate(env)

    body = _form({"CallSid": SID})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}&call_ref={mint_call_ref(record_id)}",
            content=body,
            headers=_telnyx_headers(env, body),
        )

    _assert_spoken_hangup(response.text)
    row = await _row(env, record_id)
    assert row.provider_call_id == SID
    assert row.status == "failed"
    assert row.ended_at is not None
    assert row.termination_reason == "agent_inactive"


@pytest.mark.asyncio
async def test_a_retried_refusal_gets_the_same_goodbye(env: dict[str, Any]) -> None:
    record_id = await _seed_row(env, "telnyx", SID)
    await _deactivate(env)
    body = _form({"CallSid": SID})
    headers = _telnyx_headers(env, body)  # one signature: a genuine carrier retry
    url = f"/webhooks/telnyx/answer?agent_id={env['agent_id']}"
    async with _client() as client:
        first = await client.post(url, content=body, headers=headers)
        again = await client.post(url, content=body, headers=headers)

    assert first.status_code == again.status_code == 200
    _assert_spoken_hangup(first.text)
    assert again.text == first.text
    assert (await _row(env, record_id)).status == "failed"
