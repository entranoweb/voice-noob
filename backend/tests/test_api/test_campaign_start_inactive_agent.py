"""Starting a campaign whose agent is switched off is refused up front."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select, update

from app.models.agent import Agent
from app.models.campaign import Campaign, CampaignContact, CampaignContactStatus, CampaignStatus
from app.models.contact import Contact
from tests.test_api.test_tenant_isolation import World, world  # noqa: F401, TC001


async def _campaign_with_inactive_agent(world: World) -> str:  # noqa: F811
    alice = world.alice
    response = await world.client.post(
        "/api/v1/campaigns",
        headers=alice.headers,
        json={
            "workspace_id": str(alice.workspace.id),
            "agent_id": str(alice.agent.id),
            "name": "Recall",
            "from_phone_number": "+442079460002",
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
        await session.execute(
            update(Agent).where(Agent.id == alice.agent.id).values(is_active=False)
        )
        await session.commit()
    return str(campaign_id)


@pytest.mark.asyncio
async def test_start_is_refused_for_an_inactive_agent(world: World) -> None:  # noqa: F811
    campaign_id = await _campaign_with_inactive_agent(world)

    response = await world.client.post(
        f"/api/v1/campaigns/{campaign_id}/start", headers=world.alice.headers
    )

    assert response.status_code == 400
    assert "inactive" in response.json()["detail"]
    async with world.sessions() as session:
        row = (
            await session.execute(select(Campaign).where(Campaign.id == uuid.UUID(campaign_id)))
        ).scalar_one()
    assert row.status == CampaignStatus.DRAFT.value
