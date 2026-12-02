"""A running campaign whose agent is switched off dials nobody.

Before: the worker never looked at ``Agent.is_active``. Every contact was dialled,
answered with a goodbye (the stream door closes 4003 for an inactive agent) and had
an attempt spent, until the attempts ran out.
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.campaign import Campaign, CampaignContact, CampaignStatus
from tests.unit.test_campaign_dialer import (  # noqa: F401
    FakeTelephony,
    _contacts,
    _no_admission_cap,
    _pass,
    _seed,
)

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs Postgres (TEST_DATABASE_URL)"
)


@pytest.fixture
def factory(test_engine: Any) -> async_sessionmaker[AsyncSession]:
    from sqlalchemy.ext.asyncio import async_sessionmaker as maker

    return maker(test_engine, expire_on_commit=False, autoflush=False)


async def _deactivate(factory: Any, campaign_id: uuid.UUID) -> None:
    async with factory() as db:
        agent_id = await db.scalar(select(Campaign.agent_id).where(Campaign.id == campaign_id))
        await db.execute(update(Agent).where(Agent.id == agent_id).values(is_active=False))
        await db.commit()


async def _campaign(factory: Any, campaign_id: uuid.UUID) -> Campaign:
    async with factory() as db:
        return (await db.execute(select(Campaign).where(Campaign.id == campaign_id))).scalar_one()


@pytest.mark.asyncio
async def test_inactive_agent_campaign_dials_nothing_and_pauses(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=3)
    await _deactivate(factory, campaign_id)
    service = FakeTelephony()

    await _pass(factory, campaign_id, service)

    assert service.dials == 0
    contacts = await _contacts(factory, campaign_id)
    assert [c.status for c in contacts] == ["pending"] * 3
    assert [c.attempts for c in contacts] == [0] * 3
    async with factory() as db:
        assert (await db.execute(select(CallRecord))).scalars().all() == []
    campaign = await _campaign(factory, campaign_id)
    assert campaign.status == CampaignStatus.PAUSED.value
    assert campaign.last_error is not None
    assert "inactive" in campaign.last_error


@pytest.mark.asyncio
async def test_active_agent_campaign_still_dials(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=2)
    service = FakeTelephony()

    await _pass(factory, campaign_id, service)

    assert service.dials == 2
    assert (await _campaign(factory, campaign_id)).status == CampaignStatus.RUNNING.value
    contacts = await _contacts(factory, campaign_id)
    assert isinstance(contacts[0], CampaignContact)
