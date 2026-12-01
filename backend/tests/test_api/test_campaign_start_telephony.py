"""Starting a campaign in a workspace that cannot place calls is refused up front.

It used to answer 200 "running" and then never dial: the worker logged a warning
every poll and the campaign stayed running with contacts pending.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.core.auth import user_id_to_uuid
from app.models.campaign import Campaign, CampaignContact, CampaignContactStatus, CampaignStatus
from app.models.contact import Contact
from app.models.user_settings import UserSettings
from tests.test_api.test_tenant_isolation import World, world  # noqa: F401, TC001

FROM_NUMBER = "+442079460002"


async def _campaign_with_contact(world: World) -> str:  # noqa: F811
    alice = world.alice
    response = await world.client.post(
        "/api/v1/campaigns",
        headers=alice.headers,
        json={
            "workspace_id": str(alice.workspace.id),
            "agent_id": str(alice.agent.id),
            "name": "Recall",
            "from_phone_number": FROM_NUMBER,
        },
    )
    assert response.status_code == 200, response.text
    campaign_id = response.json()["id"]
    async with world.sessions() as session:
        contact = Contact(
            user_id=alice.user.id,
            workspace_id=alice.workspace.id,
            first_name="Test",
            phone_number="+447700900001",
        )
        session.add(contact)
        await session.commit()
        await session.refresh(contact)
        campaign = (
            await session.execute(select(Campaign).where(Campaign.id == uuid.UUID(campaign_id)))
        ).scalar_one()
        session.add(
            CampaignContact(
                campaign_id=campaign.id,
                contact_id=contact.id,
                status=CampaignContactStatus.PENDING.value,
            )
        )
        campaign.total_contacts = 1
        await session.commit()
    return str(campaign_id)


async def _status(world: World, campaign_id: str) -> str:  # noqa: F811
    async with world.sessions() as session:
        row = (
            await session.execute(select(Campaign).where(Campaign.id == uuid.UUID(campaign_id)))
        ).scalar_one()
        return row.status


async def _give_credentials(world: World, **creds: str) -> None:  # noqa: F811
    async with world.sessions() as session:
        session.add(
            UserSettings(
                user_id=user_id_to_uuid(world.alice.user.id),
                workspace_id=world.alice.workspace.id,
                **creds,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_start_is_refused_without_telephony(world: World) -> None:  # noqa: F811
    campaign_id = await _campaign_with_contact(world)

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/start", headers=world.alice.headers
    )

    assert response.status_code == 400
    assert "telephony credentials" in response.json()["detail"]
    assert await _status(world, campaign_id) == CampaignStatus.DRAFT.value


@pytest.mark.asyncio
async def test_start_is_refused_with_half_a_twilio_config(world: World) -> None:  # noqa: F811
    campaign_id = await _campaign_with_contact(world)
    await _give_credentials(world, twilio_account_sid="ACtest")

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/start", headers=world.alice.headers
    )

    assert response.status_code == 400
    assert await _status(world, campaign_id) == CampaignStatus.DRAFT.value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "creds",
    [
        {"telnyx_api_key": "KEYtest"},
        {"twilio_account_sid": "ACtest", "twilio_auth_token": "tokentest"},
    ],
)
async def test_start_runs_with_either_provider(
    world: World,  # noqa: F811
    creds: dict[str, str],
) -> None:
    campaign_id = await _campaign_with_contact(world)
    await _give_credentials(world, **creds)

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/start", headers=world.alice.headers
    )

    assert response.status_code == 200
    assert response.json()["status"] == "running"


async def _set_status(world: World, campaign_id: str, status: CampaignStatus) -> None:  # noqa: F811
    async with world.sessions() as session:
        row = (
            await session.execute(select(Campaign).where(Campaign.id == uuid.UUID(campaign_id)))
        ).scalar_one()
        row.status = status.value
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [CampaignStatus.CANCELED, CampaignStatus.COMPLETED])
async def test_restart_is_refused_without_telephony(
    world: World,  # noqa: F811
    ended: CampaignStatus,
) -> None:
    campaign_id = await _campaign_with_contact(world)
    await _set_status(world, campaign_id, ended)

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/restart", headers=world.alice.headers
    )

    assert response.status_code == 400
    assert "telephony credentials" in response.json()["detail"]
    assert await _status(world, campaign_id) == ended.value


@pytest.mark.asyncio
async def test_restart_runs_with_credentials(world: World) -> None:  # noqa: F811
    campaign_id = await _campaign_with_contact(world)
    await _set_status(world, campaign_id, CampaignStatus.CANCELED)
    await _give_credentials(world, telnyx_api_key="KEYtest")

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/restart", headers=world.alice.headers
    )

    assert response.status_code == 200
    assert response.json()["status"] == "running"
