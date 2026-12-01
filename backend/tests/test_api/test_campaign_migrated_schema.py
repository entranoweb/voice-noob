"""A campaign can be created on the schema the migrations build.

The rest of the suite builds its schema from the models, so it cannot see a
model that disagrees with the migrations. ``campaigns.calling_days`` is an
``integer[]`` column in the migrated database; the model declared it JSON and
every ``POST /api/v1/campaigns`` failed with a 500 on a real database.

This test builds its own database with ``alembic upgrade head`` and posts to
the real endpoint with a real bearer token. Needs ``TEST_DATABASE_URL`` (CI sets
it; locally, point it at a throwaway server).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from datetime import datetime, time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
import pytz
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.auth import create_access_token, get_password_hash
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.models.agent import Agent
from app.models.campaign import Campaign, CampaignContact
from app.models.contact import Contact
from app.models.user import User
from app.models.user_settings import UserSettings
from app.models.workspace import AgentWorkspace, Workspace
from app.services import call_admission
from app.services.campaign_worker import CampaignWorker
from app.services.telephony.base import CallInfo, CallStatus
from app.services.telephony.telnyx_service import TelnyxService

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

BACKEND = Path(__file__).resolve().parents[2]
SERVER = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not SERVER.startswith("postgresql"),
    reason="needs PostgreSQL: set TEST_DATABASE_URL (CI does)",
)


def _alembic_upgrade_head(url: str) -> None:
    env = {**os.environ, "DATABASE_URL": url, "DEBUG": "true"}
    done = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


@pytest_asyncio.fixture
async def migrated_sessions() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    """A session factory on a database built by ``alembic upgrade head``."""
    name = f"campaign_schema_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(SERVER, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(SERVER).set(database=name).render_as_string(hide_password=False)
    _alembic_upgrade_head(url)
    engine = create_async_engine(url)
    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest_asyncio.fixture
async def migrated_world(
    test_redis: Any, migrated_sessions: async_sessionmaker[AsyncSession]
) -> AsyncGenerator[tuple[AsyncClient, Any, Any], None]:
    sessions = migrated_sessions

    async with sessions() as session:
        user = User(
            email="campaign-schema@example.com",
            hashed_password=get_password_hash("correct-horse-battery"),
            full_name="Campaign Schema",
            is_active=True,
            is_superuser=False,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        workspace = Workspace(user_id=user.id, name="Schema workspace")
        agent = Agent(
            user_id=user.id,
            name="Schema agent",
            system_prompt="You answer the phone.",
            pricing_tier="premium",
            is_active=True,
            enabled_tools=[],
            enabled_tool_ids={},
        )
        session.add_all([workspace, agent])
        await session.commit()
        await session.refresh(workspace)
        await session.refresh(agent)
        session.add(AgentWorkspace(agent_id=agent.id, workspace_id=workspace.id, is_default=True))
        await session.commit()
        user_id = user.id

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with sessions() as session:
            yield session

    async def override_get_redis() -> Any:
        return test_redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    transport = ASGITransport(app=app)  # type: ignore[arg-type]
    headers = {"Authorization": f"Bearer {create_access_token(user_id)}"}
    try:
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, headers, (agent.id, workspace.id)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_campaign_with_calling_days_is_created_and_read_back(
    migrated_world: tuple[AsyncClient, Any, Any],
) -> None:
    client, headers, (agent_id, workspace_id) = migrated_world
    created = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Weekday reminders",
            "from_phone_number": "+447700900001",
            "agent_id": str(agent_id),
            "workspace_id": str(workspace_id),
            "calling_days": [4, 0, 2, 0],
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["calling_days"] == [0, 2, 4]

    fetched = await client.get(f"/api/v1/campaigns/{created.json()['id']}", headers=headers)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["calling_days"] == [0, 2, 4]


@pytest.mark.asyncio
async def test_campaign_without_calling_days_means_every_day(
    migrated_world: tuple[AsyncClient, Any, Any],
) -> None:
    client, headers, (agent_id, workspace_id) = migrated_world
    created = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Any day",
            "from_phone_number": "+447700900001",
            "agent_id": str(agent_id),
            "workspace_id": str(workspace_id),
        },
    )
    assert created.status_code == 200, created.text
    assert created.json()["calling_days"] is None


@pytest.mark.asyncio
async def test_update_normalises_calling_days_like_create(
    migrated_world: tuple[AsyncClient, Any, Any],
) -> None:
    client, headers, (agent_id, workspace_id) = migrated_world
    created = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Update days",
            "from_phone_number": "+447700900001",
            "agent_id": str(agent_id),
            "workspace_id": str(workspace_id),
        },
    )
    assert created.status_code == 200, created.text
    url = f"/api/v1/campaigns/{created.json()['id']}"

    updated = await client.put(url, headers=headers, json={"calling_days": [4, 0, 2, 0]})
    assert updated.status_code == 200, updated.text
    assert updated.json()["calling_days"] == [0, 2, 4]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [[9, 9], [-1], [0, 7]])
async def test_update_rejects_calling_days_outside_0_to_6(
    migrated_world: tuple[AsyncClient, Any, Any], bad: list[int]
) -> None:
    client, headers, (agent_id, workspace_id) = migrated_world
    created = await client.post(
        "/api/v1/campaigns",
        headers=headers,
        json={
            "name": "Bad days",
            "from_phone_number": "+447700900001",
            "agent_id": str(agent_id),
            "workspace_id": str(workspace_id),
            "calling_days": [1],
        },
    )
    assert created.status_code == 200, created.text
    url = f"/api/v1/campaigns/{created.json()['id']}"

    rejected = await client.put(url, headers=headers, json={"calling_days": bad})
    assert rejected.status_code == 422, rejected.text
    kept = await client.get(url, headers=headers)
    assert kept.json()["calling_days"] == [1]


# The worker's "may I call now" decision reads calling_days from a real integer[].

DUMMY_KEY = "dummy-key-not-a-real-credential"


async def _seed_due_campaign(
    sessions: async_sessionmaker[AsyncSession], calling_days: list[int] | None
) -> uuid.UUID:
    async with sessions() as db:
        user = User(
            email="worker-days@example.test",
            hashed_password="not-a-real-hash",  # noqa: S106
            is_active=True,
        )
        db.add(user)
        await db.flush()
        workspace = Workspace(user_id=user.id, name="Worker workspace", settings={})
        agent = Agent(
            user_id=user.id, name="Worker agent", system_prompt="p", pricing_tier="balanced"
        )
        db.add_all([workspace, agent])
        await db.flush()
        owner = uuid.uuid4()
        db.add(UserSettings(user_id=owner, workspace_id=workspace.id, telnyx_api_key=DUMMY_KEY))
        campaign = Campaign(
            user_id=owner,
            workspace_id=workspace.id,
            agent_id=agent.id,
            name="Due now",
            status="running",
            from_phone_number="+447700900002",
            calling_hours_start=time(0, 0),
            calling_hours_end=time(23, 59, 59),
            calling_days=calling_days,
            timezone="UTC",
            calls_per_minute=600,
        )
        db.add(campaign)
        contact = Contact(user_id=user.id, first_name="n", phone_number="+447700900100")
        db.add(contact)
        await db.flush()
        db.add(CampaignContact(campaign_id=campaign.id, contact_id=contact.id, priority=0))
        await db.commit()
        return campaign.id


async def _worker_pass(
    sessions: async_sessionmaker[AsyncSession],
    campaign_id: uuid.UUID,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], list[int] | None]:
    """One real worker pass; only the carrier request is replaced (no network)."""
    dials: list[dict[str, Any]] = []

    async def fake_initiate_call(self: TelnyxService, **kwargs: Any) -> CallInfo:
        assert self.api_key == DUMMY_KEY
        dials.append(kwargs)
        return CallInfo(call_id="carrier-1", status=CallStatus.INITIATED)

    monkeypatch.setattr(TelnyxService, "initiate_call", fake_initiate_call)
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 0)
    worker = CampaignWorker("https://example.test")
    async with sessions() as db:
        campaign = (
            await db.execute(select(Campaign).where(Campaign.id == campaign_id))
        ).scalar_one()
        read_back = campaign.calling_days
        await worker._process_campaign(campaign, db)
    return dials, read_back


@pytest.mark.asyncio
@pytest.mark.parametrize("days_offset", [None, 0], ids=["every-day-list", "today-only"])
async def test_worker_dials_when_today_is_in_calling_days(
    migrated_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    days_offset: int | None,
) -> None:
    today = datetime.now(pytz.UTC).weekday()
    days = list(range(7)) if days_offset is None else [today]
    campaign_id = await _seed_due_campaign(migrated_sessions, days)
    dials, read_back = await _worker_pass(migrated_sessions, campaign_id, monkeypatch)
    assert read_back == days
    assert all(isinstance(day, int) for day in read_back)
    assert len(dials) == 1


@pytest.mark.asyncio
async def test_worker_does_not_dial_when_today_is_not_in_calling_days(
    migrated_sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    other_day = (datetime.now(pytz.UTC).weekday() + 3) % 7
    campaign_id = await _seed_due_campaign(migrated_sessions, [other_day])
    dials, read_back = await _worker_pass(migrated_sessions, campaign_id, monkeypatch)
    assert read_back == [other_day]
    assert dials == []
