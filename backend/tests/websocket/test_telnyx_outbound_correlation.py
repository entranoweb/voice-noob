"""Outbound Telnyx calls: the dial response carries no call id, so the row is
correlated through a signed ``call_ref`` and filled in by the first webhook.

Telnyx documents ``InitiateCallResult`` as ``from``, ``to``, ``status`` only
(https://developers.telnyx.com/api-reference/texml-rest-commands/initiate-an-outbound-call).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import select

from app.api import telephony as telephony_api
from app.core.call_ref import mint_call_ref, parse_call_ref
from app.models.agent import Agent
from app.models.call_record import CallDirection, CallRecord
from app.models.workspace import Workspace
from app.services.telephony.base import CallInfo
from app.services.telephony.telnyx_service import TelnyxConfigError
from tests.websocket.test_webhook_replay import (
    AGENT_NUMBER,
    CALLER_NUMBER,
    _client,
    _form,
    _telnyx_headers,
    _twilio_headers,
)
from tests.websocket.test_webhook_replay import env as env  # noqa: PLC0414

SID = "v3:carrier-call-id"


async def _seed_unbound(env: dict[str, Any], agent_id: uuid.UUID | None = None) -> uuid.UUID:
    async with env["session_maker"]() as session:
        record = CallRecord(
            user_id=uuid.uuid4(),
            provider="telnyx",
            provider_call_id=None,
            agent_id=agent_id or uuid.UUID(env["agent_id"]),
            direction=CallDirection.OUTBOUND.value,
            status="initiated",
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


def test_call_ref_round_trips_and_rejects_forgeries() -> None:
    record_id = uuid.uuid4()
    ref = mint_call_ref(record_id)
    assert parse_call_ref(ref) == record_id
    assert parse_call_ref(None) is None
    assert parse_call_ref(f"{record_id}.AAAA") is None
    assert parse_call_ref(f"{uuid.uuid4()}.{ref.split('.')[1]}") is None
    assert parse_call_ref("not-a-ref") is None


@pytest.mark.asyncio
async def test_answer_webhook_binds_the_carrier_call_id(env: dict[str, Any]) -> None:
    record_id = await _seed_unbound(env)
    ref = mint_call_ref(record_id)
    body = _form({"CallSid": SID})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}&call_ref={ref}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert "token=" in response.text
    assert (await _row(env, record_id)).provider_call_id == SID


@pytest.mark.asyncio
async def test_a_forged_call_ref_binds_nothing(env: dict[str, Any]) -> None:
    record_id = await _seed_unbound(env)
    forged = f"{record_id}.AAAAAAAAAAAAAAAAAAAAAA"
    body = _form({"CallSid": SID})
    async with _client() as client:
        await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}&call_ref={forged}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert (await _row(env, record_id)).provider_call_id is None


@pytest.mark.asyncio
async def test_status_callback_before_answer_binds_and_updates(env: dict[str, Any]) -> None:
    record_id = await _seed_unbound(env)
    ref = mint_call_ref(record_id)
    body = _form({"CallSid": SID, "CallStatus": "ringing"})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/status?call_ref={ref}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert response.json() == {"status": "received"}
    row = await _row(env, record_id)
    assert row.provider_call_id == SID
    assert row.status == "ringing"


@pytest.mark.asyncio
async def test_status_callback_without_a_call_sid_never_lands_on_an_unbound_row(
    env: dict[str, Any],
) -> None:
    record_id = await _seed_unbound(env)
    body = _form({"CallStatus": "completed"})
    async with _client() as client:
        await client.post(
            "/webhooks/telnyx/status", content=body, headers=_telnyx_headers(env, body)
        )
    row = await _row(env, record_id)
    assert (row.provider_call_id, row.status) == (None, "initiated")


@pytest.mark.asyncio
async def test_a_bound_id_is_never_overwritten(env: dict[str, Any]) -> None:
    record_id = await _seed_unbound(env)
    ref = mint_call_ref(record_id)
    async with _client() as client:
        for sid in (SID, "v3:someone-else"):
            body = _form({"CallSid": sid, "CallStatus": "ringing"})
            await client.post(
                f"/webhooks/telnyx/status?call_ref={ref}",
                content=body,
                headers=_telnyx_headers(env, body),
            )
    assert (await _row(env, record_id)).provider_call_id == SID


@pytest.mark.asyncio
async def test_status_without_a_call_sid_but_with_a_valid_call_ref_changes_nothing(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verified ``completed`` with no CallSid must not finish the unbound row
    or fire QA, even though its call_ref is genuine."""
    qa = AsyncMock()
    monkeypatch.setattr(telephony_api, "trigger_qa_evaluation", qa)
    record_id = await _seed_unbound(env)
    ref = mint_call_ref(record_id)
    body = _form({"CallStatus": "completed"})
    async with _client() as client:
        await client.post(
            f"/webhooks/telnyx/status?call_ref={ref}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    row = await _row(env, record_id)
    assert (row.provider_call_id, row.status, row.ended_at) == (None, "initiated", None)
    qa.assert_not_called()


async def _other_agent(env: dict[str, Any]) -> uuid.UUID:
    async with env["session_maker"]() as session:
        mine = await session.get(Agent, uuid.UUID(env["agent_id"]))
        assert mine is not None
        other = Agent(
            id=uuid.uuid4(),
            user_id=mine.user_id,
            name="Tenant B",
            system_prompt="x",
            is_active=True,
            voice="shimmer",
            language="en",
            enabled_tools=[],
            pricing_tier="starter",
        )
        session.add(other)
        await session.commit()
        return other.id


@pytest.mark.asyncio
async def test_a_call_ref_for_another_agents_row_is_not_bound_by_this_agents_webhook(
    env: dict[str, Any],
) -> None:
    other_row = await _seed_unbound(env, await _other_agent(env))
    ref = mint_call_ref(other_row)
    body = _form({"CallSid": SID})
    async with _client() as client:
        await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}&call_ref={ref}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert (await _row(env, other_row)).provider_call_id is None


@pytest.mark.asyncio
async def test_an_expired_call_ref_binds_nothing(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.core.call_ref as call_ref_module

    record_id = await _seed_unbound(env)
    ref = mint_call_ref(record_id)
    assert parse_call_ref(ref) == record_id
    real = call_ref_module.time.time()
    monkeypatch.setattr(call_ref_module.time, "time", lambda: real + 2 * 3600)
    assert parse_call_ref(ref) is None
    body = _form({"CallSid": SID})
    async with _client() as client:
        await client.post(
            f"/webhooks/telnyx/answer?agent_id={env['agent_id']}&call_ref={ref}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert (await _row(env, record_id)).provider_call_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_rows", [1, 2])
async def test_twilio_status_with_no_call_sid_is_not_a_500(
    env: dict[str, Any], empty_rows: int
) -> None:
    for _ in range(empty_rows):
        await _seed_unbound(env)
    params = {"CallStatus": "completed"}
    async with _client() as client:
        response = await client.post(
            "/webhooks/twilio/status",
            content=_form(params),
            headers=_twilio_headers("/webhooks/twilio/status", params),
        )
    assert response.status_code < 500


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("issued", "mac"),
    [("%C3%A9", "x"), ("9999999999", "x"), ("-1", "x"), ("1.5", "x"), ("1", "%C3%A9")],
)
async def test_a_malformed_or_future_call_ref_is_ignored_not_a_500(
    env: dict[str, Any], issued: str, mac: str
) -> None:
    record_id = await _seed_unbound(env)
    body = _form({"CallSid": SID, "CallStatus": "ringing"})
    async with _client() as client:
        response = await client.post(
            f"/webhooks/telnyx/status?call_ref={record_id}.{issued}.{mac}",
            content=body,
            headers=_telnyx_headers(env, body),
        )
    assert response.status_code < 500
    assert (await _row(env, record_id)).provider_call_id is None


def test_a_call_ref_issued_in_the_future_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    import app.core.call_ref as call_ref_module

    record_id = uuid.uuid4()
    real = call_ref_module.time.time()
    monkeypatch.setattr(call_ref_module.time, "time", lambda: real + 3600)
    ref = mint_call_ref(record_id)
    monkeypatch.setattr(call_ref_module.time, "time", lambda: real)
    assert parse_call_ref(ref) is None


# --- the manual dial endpoint -------------------------------------------------


async def _dial(env: dict[str, Any], service: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(telephony_api, "get_telnyx_service", AsyncMock(return_value=service))
    monkeypatch.setattr(telephony_api, "get_twilio_service", AsyncMock(return_value=None))
    request = MagicMock()
    request.base_url = "https://voice.example.com/"
    async with env["session_maker"]() as session:
        agent = await session.get(Agent, uuid.UUID(env["agent_id"]))
        assert agent is not None
        workspace = Workspace(id=uuid.uuid4(), user_id=agent.user_id, name="Main")
        session.add(workspace)
        await session.commit()
        body = telephony_api.InitiateCallRequest(
            agent_id=env["agent_id"], to_number="+447700900002", from_number="+447700900001"
        )
        # past the rate limiter, which needs a real Request
        return await telephony_api.initiate_call.__wrapped__(
            call_request=body,
            request=request,
            current_user=SimpleNamespace(id=agent.user_id),
            db=session,
            workspace_id=str(workspace.id),
        )


def _service(dial: Any) -> Any:
    service = MagicMock()
    service.initiate_call = dial
    return service


@pytest.mark.asyncio
async def test_dial_endpoint_records_no_provider_id_it_was_not_given(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    dial = AsyncMock(return_value=CallInfo(call_id="", call_control_id=None))
    response = await _dial(env, _service(dial), monkeypatch)

    kwargs = dial.await_args.kwargs
    ref = parse_call_ref(httpx.URL(kwargs["webhook_url"]).params["call_ref"])
    assert ref is not None
    assert (
        httpx.URL(kwargs["status_callback_url"]).params["call_ref"]
        == httpx.URL(kwargs["webhook_url"]).params["call_ref"]
    )
    row = await _row(env, ref)
    assert row.provider_call_id is None
    assert row.direction == CallDirection.OUTBOUND.value
    assert response.call_control_id is None
    assert response.call_id == str(ref)


@pytest.mark.asyncio
async def test_dial_endpoint_marks_the_row_failed_when_nothing_was_dialled(
    env: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    dial = AsyncMock(side_effect=TelnyxConfigError("TELNYX_ACCOUNT_SID is not set"))
    with pytest.raises(HTTPException) as caught:
        await _dial(env, _service(dial), monkeypatch)
    assert caught.value.status_code == 400
    assert "TELNYX_ACCOUNT_SID" in str(caught.value.detail)
    async with env["session_maker"]() as session:
        rows = (await session.execute(select(CallRecord))).scalars().all()
    assert [r.status for r in rows] == ["failed"]
    assert all(r.ended_at is not None for r in rows)
