"""calls_per_minute and the per-workspace outbound cap hold across workers.

Several simulated workers (each its own session and worker object) share one
Postgres, which is what separates the processes in production. The carrier client
is a fake; nothing is dialled.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api import telephony
from app.models.agent import Agent
from app.models.call_record import CallDirection, CallRecord, CallStatus
from app.models.campaign import Campaign
from app.models.user import User
from app.models.workspace import Workspace
from app.services import call_admission, outbound_limits
from app.services.telephony.base import CallInfo
from app.services.telephony.base import CallStatus as CarrierStatus
from tests.unit.test_campaign_dialer import (
    FakeTelephony,
    _campaign,
    _pass,
    _records,
    _seed,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs Postgres (TEST_DATABASE_URL)"
)


@pytest.fixture(autouse=True)
def _no_admission_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 0)


@pytest.fixture
def factory(test_engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, expire_on_commit=False, autoflush=False)


async def _set_campaign(factory: Any, campaign_id: uuid.UUID, **values: Any) -> None:
    async with factory() as db:
        await db.execute(update(Campaign).where(Campaign.id == campaign_id).values(**values))
        await db.commit()


async def _workspace_id(factory: Any, campaign_id: uuid.UUID) -> uuid.UUID:
    return (await _campaign(factory, campaign_id)).workspace_id


async def _passes(
    factory: Any, campaign_id: uuid.UUID, service: FakeTelephony, workers: int
) -> None:
    await asyncio.gather(*(_pass(factory, campaign_id, service) for _ in range(workers)))


async def test_workers_share_calls_per_minute(factory: async_sessionmaker[AsyncSession]) -> None:
    campaign_id = await _seed(factory, contacts=30, max_concurrent=30)
    await _set_campaign(factory, campaign_id, calls_per_minute=4)
    service = FakeTelephony()
    # Four workers, each ticking three times inside the same minute (their loops
    # are not in step, so their ticks do not overlap): 12 ticks, 1 minute.
    for _ in range(12):
        await _pass(factory, campaign_id, service)
    assert service.dials == 4  # on main every tick dials its own share: 12


async def test_rate_budget_comes_back_as_the_window_moves(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=10, max_concurrent=10)
    await _set_campaign(factory, campaign_id, calls_per_minute=2)
    service = FakeTelephony()
    for _ in range(6):
        await _pass(factory, campaign_id, service)
    assert service.dials == 2
    async with factory() as db:  # the minute passes
        await db.execute(update(CallRecord).values(created_at=datetime(2020, 1, 1, tzinfo=UTC)))
        await db.commit()
    await _pass(factory, campaign_id, service)
    assert service.dials == 3  # one per tick again, up to 2 in the new window


async def test_workspace_cap_holds_across_campaigns_and_workers(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_limits.settings, "MAX_OUTBOUND_CALLS_PER_WORKSPACE", 3)
    first = await _seed(factory, contacts=10, max_concurrent=10)
    service = FakeTelephony(delay=0.1)
    await _passes(factory, first, service, 5)
    assert service.dials == 3
    assert len([r for r in await _records(factory) if r.status == CallStatus.INITIATED.value]) == 3
    # Ended calls give their lines back.
    async with factory() as db:
        await db.execute(
            update(CallRecord).values(status=CallStatus.COMPLETED.value, ended_at=datetime.now(UTC))
        )
        await db.commit()
    await _pass(factory, first, service)
    assert service.dials == 6


async def test_workspace_override_beats_default(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_limits.settings, "MAX_OUTBOUND_CALLS_PER_WORKSPACE", 1)
    campaign_id = await _seed(factory, contacts=10, max_concurrent=10)
    ws = await _workspace_id(factory, campaign_id)
    async with factory() as db:
        await db.execute(
            update(Workspace).where(Workspace.id == ws).values(max_concurrent_outbound_calls=4)
        )
        await db.commit()
    service = FakeTelephony()
    await _passes(factory, campaign_id, service, 3)
    assert service.dials == 4


async def test_other_workspace_is_not_limited_by_a_busy_one(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_limits.settings, "MAX_OUTBOUND_CALLS_PER_WORKSPACE", 2)
    async with factory() as db:
        assert await outbound_limits.outbound_in_flight(db, uuid.uuid4()) == 0
    campaign_id = await _seed(factory, contacts=5, max_concurrent=5)
    service = FakeTelephony()
    await _passes(factory, campaign_id, service, 2)
    assert service.dials == 2
    async with factory() as db:
        ws = await _workspace_id(factory, campaign_id)
        assert await outbound_limits.outbound_in_flight(db, ws) == 2
        assert await outbound_limits.outbound_in_flight(db, uuid.uuid4()) == 0


async def test_cap_zero_disables(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_limits.settings, "MAX_OUTBOUND_CALLS_PER_WORKSPACE", 0)
    campaign_id = await _seed(factory, contacts=12, max_concurrent=12)
    service = FakeTelephony()
    await _pass(factory, campaign_id, service)
    assert service.dials >= 5


async def test_manual_dial_refused_at_workspace_cap_and_races_do_not_overshoot(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbound_limits.settings, "MAX_OUTBOUND_CALLS_PER_WORKSPACE", 2)
    async with factory() as db:
        user = User(email="m@example.test", hashed_password="x", full_name="T", is_active=True)  # noqa: S106
        db.add(user)
        await db.flush()
        ws = Workspace(id=uuid.uuid4(), name="w", user_id=user.id, settings={})
        agent = Agent(
            id=uuid.uuid4(), user_id=user.id, name="a", system_prompt="p", pricing_tier="balanced"
        )
        db.add_all([ws, agent])
        await db.commit()
        user_id, ws_id, agent_id = user.id, ws.id, agent.id

    telnyx = MagicMock()
    telnyx.initiate_call = AsyncMock(
        return_value=CallInfo(call_id="", status=CarrierStatus.INITIATED)
    )
    monkeypatch.setattr(telephony, "get_telnyx_service", AsyncMock(return_value=telnyx))
    monkeypatch.setattr(telephony, "get_twilio_service", AsyncMock(return_value=None))
    monkeypatch.setattr(telephony, "build_answer_webhook_url", lambda *_a, **_k: "https://x.test/a")
    monkeypatch.setattr(
        telephony, "build_status_callback_url", lambda *_a, **_k: "https://x.test/s"
    )
    dial = telephony.initiate_call
    dial = getattr(dial, "__wrapped__", dial)

    async def one() -> int:
        body = telephony.InitiateCallRequest(
            agent_id=str(agent_id), to_number="+447700900111", from_number="+447700900002"
        )
        async with factory() as db:
            try:
                await dial(
                    call_request=body,
                    request=MagicMock(),
                    current_user=MagicMock(id=user_id),
                    db=db,
                    workspace_id=str(ws_id),
                )
            except HTTPException as exc:
                return exc.status_code
            return 200

    codes = await asyncio.gather(*(one() for _ in range(6)))
    assert sorted(codes) == [200, 200, 429, 429, 429, 429]
    assert telnyx.initiate_call.await_count == 2
    async with factory() as db:
        rows = (await db.execute(select(CallRecord))).scalars().all()
    assert all(r.direction == CallDirection.OUTBOUND.value for r in rows)
    assert len(rows) == 2


class _Registry:
    """A stand-in Redis for the call registry: empty, hung, or broken."""

    def __init__(self, mode: str) -> None:
        self.mode = mode

    async def scan_iter(self, **_: Any) -> Any:
        if self.mode == "hang":
            await asyncio.sleep(30)
        if self.mode == "error":
            raise ConnectionError("redis down")
        return
        yield  # pragma: no cover - makes this an (empty) async generator


@pytest.mark.parametrize(("mode", "dials"), [("up", 1), ("hang", 0), ("error", 0)])
async def test_campaign_dials_nothing_when_the_registry_cannot_be_read(
    factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    dials: int,
) -> None:
    from app.services import call_registry, campaign_worker

    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 5)
    monkeypatch.setattr(campaign_worker.settings, "CALL_ADMISSION_COUNT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(call_registry.settings, "ENABLE_CALL_REGISTRY", True)
    monkeypatch.setattr(call_registry, "get_redis", AsyncMock(return_value=_Registry(mode)))
    refusals: list[str] = []
    monkeypatch.setattr(campaign_worker, "record_redis_refusal", refusals.append)
    campaign_id = await _seed(factory, contacts=3, max_concurrent=3)
    await _set_campaign(factory, campaign_id, calls_per_minute=1)
    service = FakeTelephony()
    await _pass(factory, campaign_id, service)
    assert service.dials == dials  # on main an unreadable registry counts as 0 live: dials
    assert refusals == ([] if mode == "up" else ["campaign_admission"])
