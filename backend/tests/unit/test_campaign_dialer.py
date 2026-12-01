"""The campaign dialer against a real Postgres.

Mocks cannot show these: the cap and the claim are row locks and commits, so the
tests need a database that enforces them (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import requests
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from twilio.base.exceptions import TwilioRestException

from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.campaign import Campaign, CampaignContact, CampaignContactStatus
from app.models.contact import Contact
from app.models.user import User
from app.models.workspace import Workspace
from app.services import call_admission
from app.services.campaign_worker import CampaignWorker
from app.services.telephony.base import CallInfo, CallStatus
from app.services.telephony.twilio_service import TwilioTimeoutError

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs Postgres (TEST_DATABASE_URL)"
)

CALLING = CampaignContactStatus.CALLING.value
PENDING = CampaignContactStatus.PENDING.value
FAILED = CampaignContactStatus.FAILED.value


class Crash(BaseException):
    """The process dying mid-call: not an Exception, so no handler can absorb it."""


class FakeTelephony:
    def __init__(
        self, *, error: BaseException | None = None, delay: float = 0.0, crash: bool = False
    ) -> None:
        self.error = error
        self.delay = delay
        self.crash = crash
        self.dials = 0

    async def initiate_call(self, **_: Any) -> CallInfo:
        self.dials += 1
        await asyncio.sleep(self.delay)
        if self.crash:
            raise Crash
        if self.error:
            raise self.error
        return CallInfo(call_id=f"carrier-{self.dials}", status=CallStatus.INITIATED)


@pytest.fixture(autouse=True)
def _no_admission_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 0)


@pytest.fixture
def factory(test_engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, expire_on_commit=False, autoflush=False)


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    contacts: int,
    max_concurrent: int = 5,
    max_attempts: int = 3,
) -> uuid.UUID:
    async with factory() as db:
        user = User(
            email="dialer@example.test",
            hashed_password="not-a-real-hash",  # noqa: S106
            full_name="T",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        owner = uuid.uuid4()
        workspace = Workspace(id=uuid.uuid4(), name="w", user_id=user.id, settings={})
        agent = Agent(
            id=uuid.uuid4(),
            user_id=user.id,
            name="a",
            system_prompt="p",
            pricing_tier="balanced",
        )
        db.add_all([workspace, agent])
        await db.flush()
        campaign = Campaign(
            id=uuid.uuid4(),
            user_id=owner,
            workspace_id=workspace.id,
            agent_id=agent.id,
            name="c",
            status="running",
            from_phone_number="+447700900002",
            calls_per_minute=600,
            max_concurrent_calls=max_concurrent,
            max_attempts_per_contact=max_attempts,
            retry_delay_minutes=7,
        )
        db.add(campaign)
        await db.flush()
        for i in range(contacts):
            contact = Contact(
                user_id=user.id, first_name=f"n{i}", phone_number=f"+4477009001{i:02d}"
            )
            db.add(contact)
            await db.flush()
            db.add(CampaignContact(campaign_id=campaign.id, contact_id=contact.id, priority=0))
        await db.commit()
        return campaign.id


async def _pass(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID, service: FakeTelephony
) -> None:
    """One dialer pass, as one gunicorn worker would run it."""
    worker = CampaignWorker("https://example.test")

    async def _service(*_: Any) -> FakeTelephony:
        return service

    worker._get_telephony_service = _service  # type: ignore[method-assign,assignment]
    async with factory() as db:
        campaign = (
            await db.execute(select(Campaign).where(Campaign.id == campaign_id))
        ).scalar_one()
        await worker._process_campaign(campaign, db)


async def _contacts(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID
) -> list[CampaignContact]:
    async with factory() as db:
        rows = await db.execute(
            select(CampaignContact)
            .where(CampaignContact.campaign_id == campaign_id)
            .order_by(CampaignContact.created_at)
        )
        return list(rows.scalars().all())


async def _campaign(factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID) -> Campaign:
    async with factory() as db:
        return (await db.execute(select(Campaign).where(Campaign.id == campaign_id))).scalar_one()


async def test_concurrent_passes_do_not_exceed_max_concurrent_calls(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=10, max_concurrent=2)
    service = FakeTelephony(delay=0.3)
    await asyncio.gather(*(_pass(factory, campaign_id, service) for _ in range(4)))
    contacts = await _contacts(factory, campaign_id)
    assert service.dials <= 2
    assert sum(c.status == CALLING for c in contacts) <= 2


async def test_crash_after_dial_does_not_redial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    crashing = FakeTelephony(crash=True)
    with pytest.raises(Crash):
        await _pass(factory, campaign_id, crashing)
    # The next tick, after the process came back.
    again = FakeTelephony()
    await _pass(factory, campaign_id, again)
    assert crashing.dials + again.dials == 1
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING
    assert contact.attempts == 1


async def test_carrier_call_id_is_recorded_after_dial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony())
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING
    assert contact.provider_call_id == "carrier-1"
    assert contact.attempts == 1
    assert (await _campaign(factory, campaign_id)).contacts_called == 1


def _rest_error(status: int) -> TwilioRestException:
    return TwilioRestException(status, "https://api.twilio.test/x", "boom")


AMBIGUOUS = [
    pytest.param(TwilioTimeoutError("place the call", ambiguous=True), id="read-timeout"),
    pytest.param(_rest_error(502), id="502"),
    pytest.param(_rest_error(503), id="503"),
    pytest.param(_rest_error(504), id="504"),
    pytest.param(requests.exceptions.ConnectionError("reset"), id="connection-error"),
    pytest.param(requests.exceptions.ChunkedEncodingError("cut"), id="chunked"),
]


@pytest.mark.parametrize("error", AMBIGUOUS)
async def test_ambiguous_failure_is_not_redialled(
    factory: async_sessionmaker[AsyncSession], error: Exception
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(error=error)
    await _pass(factory, campaign_id, service)
    await _pass(factory, campaign_id, service)
    (contact,) = await _contacts(factory, campaign_id)
    assert service.dials == 1
    assert contact.status == FAILED
    assert contact.last_call_outcome == "initiation_unconfirmed"
    assert contact.next_attempt_at is None
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1


async def test_definite_failure_is_retryable_not_spent_silently(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(error=_rest_error(400)))
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == PENDING
    assert contact.attempts == 1
    assert contact.last_call_outcome == "initiation_failed"
    assert contact.next_attempt_at is not None
    assert contact.next_attempt_at > datetime.now(UTC)
    assert (await _campaign(factory, campaign_id)).contacts_failed == 0


async def test_definite_failure_on_last_attempt_fails_the_contact(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1, max_attempts=1)
    await _pass(factory, campaign_id, FakeTelephony(error=_rest_error(400)))
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == FAILED
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1


async def test_a_full_line_defers_the_dial_without_spending_an_attempt(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)

    async def full() -> int:
        return 1

    monkeypatch.setattr(call_admission, "get_call_count", full)
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony()
    await _pass(factory, campaign_id, service)
    (contact,) = await _contacts(factory, campaign_id)
    assert service.dials == 0
    assert contact.status == PENDING
    assert contact.attempts == 0


async def _age(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID, **values: Any
) -> None:
    async with factory() as db:
        for cc in (
            await db.execute(
                select(CampaignContact).where(CampaignContact.campaign_id == campaign_id)
            )
        ).scalars():
            for key, value in values.items():
                setattr(cc, key, value)
        await db.commit()


async def _sweep(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as db:
        return await CampaignWorker("https://example.test")._sweep_stale_calling(db)


async def test_sweeper_resets_a_stale_calling_contact_with_a_retry_delay(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=2)
    await _pass(factory, campaign_id, FakeTelephony())
    first, second = await _contacts(factory, campaign_id)
    assert first.status == second.status == CALLING
    # One is old, one is recent.
    async with factory() as db:
        old = await db.get(CampaignContact, first.id)
        assert old is not None
        old.last_attempt_at = datetime.now(UTC) - timedelta(hours=3)
        await db.commit()

    assert await _sweep(factory) == 1
    first, second = await _contacts(factory, campaign_id)
    assert first.status == PENDING
    assert first.attempts == 1
    assert first.last_call_outcome == "stale_calling_reset"
    assert first.next_attempt_at is not None
    assert first.next_attempt_at > datetime.now(UTC)
    assert second.status == CALLING


async def test_sweeper_leaves_a_stale_row_whose_call_is_still_live(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony())
    async with factory() as db:
        campaign = (await db.execute(select(Campaign))).scalar_one()
        db.add(
            CallRecord(
                id=uuid.uuid4(),
                user_id=uuid.uuid4(),
                workspace_id=campaign.workspace_id,
                agent_id=campaign.agent_id,
                provider="twilio",
                provider_call_id="carrier-1",
                direction="outbound",
                status="in_progress",
                from_number="+447700900002",
                to_number="+447700900100",
                started_at=datetime.now(UTC),
            )
        )
        await db.commit()
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - timedelta(hours=3))
    assert await _sweep(factory) == 0
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING


async def test_repeated_crashes_end_in_failed_not_an_endless_redial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1, max_attempts=3)
    total = 0
    for _ in range(10):
        service = FakeTelephony(crash=True)
        with contextlib.suppress(Crash):
            await _pass(factory, campaign_id, service)
        total += service.dials
        await _age(
            factory,
            campaign_id,
            last_attempt_at=datetime.now(UTC) - timedelta(hours=3),
            next_attempt_at=None,
        )
        await _sweep(factory)
    (contact,) = await _contacts(factory, campaign_id)
    assert total == 3
    assert contact.status == FAILED
    assert contact.last_call_outcome == "stale_calling_exhausted"
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1
