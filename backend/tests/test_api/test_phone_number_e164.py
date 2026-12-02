"""Phone numbers are accepted from users only as E.164, so they can match an inbound ``To``."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from app.api.campaigns import CampaignCreate, CampaignUpdate
from app.api.telephony import InitiateCallRequest, PurchasePhoneNumberRequest

if TYPE_CHECKING:
    from httpx import AsyncClient

    from app.models.user import User

BAD = [
    "",
    "12345",
    "+1555abc",
    "+" + "1" * 20,
    "+0" + "447700900123",  # country code may not start with 0
    "447700900123",
    "+44\u0667\u0667\u0660\u0660\u0669\u0660\u0660\u0661\u0662\u0663",
    "+0",
    "++447700900123",
]
GOOD = "+447700900123"
UID = "00000000-0000-4000-8000-000000000001"


def _body(number: str) -> dict[str, str]:
    return {"phone_number": number, "provider_id": "carrier-id-1"}


@pytest.mark.parametrize("number", BAD)
async def test_register_rejects_malformed_number(
    authenticated_test_client: tuple[AsyncClient, User], number: str
) -> None:
    client, _ = authenticated_test_client
    resp = await client.post("/api/v1/phone-numbers", json=_body(number))
    assert resp.status_code == 422, resp.text
    assert "E.164" in resp.text or "international format" in resp.text


async def test_register_without_plus_says_how_to_fix_it(
    authenticated_test_client: tuple[AsyncClient, User],
) -> None:
    client, _ = authenticated_test_client
    resp = await client.post("/api/v1/phone-numbers", json=_body("15551234567"))
    assert resp.status_code == 422
    assert resp.json()["detail"][0]["msg"] == (
        "Use international format with a leading + and country code, e.g. +447700900123"
    )


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("+1 (555) 123-4567", "+15551234567"),
        ("+44.7700.900123", "+447700900123"),
        ("+44 7700-900-123", "+447700900123"),
    ],
)
async def test_register_removes_visual_separators_only(
    authenticated_test_client: tuple[AsyncClient, User], typed: str, stored: str
) -> None:
    client, _ = authenticated_test_client
    resp = await client.post("/api/v1/phone-numbers", json=_body(typed))
    assert resp.status_code == 201, resp.text
    assert resp.json()["phone_number"] == stored


async def test_register_accepts_e164_and_stores_it_as_sent(
    authenticated_test_client: tuple[AsyncClient, User],
) -> None:
    client, _ = authenticated_test_client
    resp = await client.post("/api/v1/phone-numbers", json=_body(f"  {GOOD} "))
    assert resp.status_code == 201, resp.text
    assert resp.json()["phone_number"] == GOOD


@pytest.mark.parametrize("number", BAD)
def test_outbound_call_and_purchase_reject_malformed(number: str) -> None:
    with pytest.raises(ValidationError):
        InitiateCallRequest(to_number=number, from_number=GOOD, agent_id="a")
    with pytest.raises(ValidationError):
        InitiateCallRequest(to_number=GOOD, from_number=number, agent_id="a")
    with pytest.raises(ValidationError):
        PurchasePhoneNumberRequest(provider="telnyx", phone_number=number)
    with pytest.raises(ValidationError):
        CampaignUpdate(from_phone_number=number)


@pytest.mark.parametrize("number", BAD)
def test_campaign_caller_id_rejects_malformed(number: str) -> None:
    with pytest.raises(ValidationError):
        CampaignCreate(workspace_id=UID, name="c", agent_id=UID, from_phone_number=number)


def test_valid_numbers_pass() -> None:
    CampaignCreate(workspace_id=UID, name="c", agent_id=UID, from_phone_number=GOOD)
    assert InitiateCallRequest(to_number=GOOD, from_number=GOOD, agent_id="a").to_number == GOOD
    assert CampaignUpdate(from_phone_number=None).from_phone_number is None
