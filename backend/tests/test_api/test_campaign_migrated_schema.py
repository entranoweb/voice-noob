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
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.auth import create_access_token, get_password_hash
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.models.agent import Agent
from app.models.user import User
from app.models.workspace import AgentWorkspace, Workspace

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
async def migrated_world(test_redis: Any) -> AsyncGenerator[tuple[AsyncClient, Any, Any], None]:
    name = f"campaign_schema_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(SERVER, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(SERVER).set(database=name).render_as_string(hide_password=False)
    _alembic_upgrade_head(url)

    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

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
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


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
