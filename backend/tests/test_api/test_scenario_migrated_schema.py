"""A test scenario can be created on the schema the migrations build.

The rest of the suite builds its schema from the models, so it cannot see a
model that disagrees with the migrations. ``test_scenarios.tags`` is a
``varchar(50)[]`` column in the migrated database; the model declared it JSON and
every ``POST /api/v1/testing/scenarios`` failed with a 500 on a real database.

This test builds its own database with ``alembic upgrade head`` and posts to the
real endpoint with a real bearer token. Needs ``TEST_DATABASE_URL`` (CI sets it;
locally, point it at a throwaway server).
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
from app.models.user import User

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

BACKEND = Path(__file__).resolve().parents[2]
SERVER = os.getenv("TEST_DATABASE_URL", "")

pytestmark = pytest.mark.skipif(
    not SERVER.startswith("postgresql"),
    reason="needs PostgreSQL: set TEST_DATABASE_URL (CI does)",
)

SCENARIO: dict[str, Any] = {
    "name": "Greeting",
    "category": "greeting",
    "difficulty": "easy",
    "caller_persona": {"name": "Caller"},
    "conversation_flow": [{"role": "user", "content": "Hello"}],
    "expected_behaviors": ["greets the caller"],
    "success_criteria": {"greeted": True},
}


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
async def migrated_client(
    test_redis: Any,
) -> AsyncGenerator[tuple[AsyncClient, dict[str, str]], None]:
    name = f"scenario_schema_{uuid.uuid4().hex[:10]}"
    admin = create_async_engine(SERVER, isolation_level="AUTOCOMMIT")
    async with admin.connect() as connection:
        await connection.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(SERVER).set(database=name).render_as_string(hide_password=False)
    _alembic_upgrade_head(url)

    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessions() as session:
        user = User(
            email="scenario-schema@example.com",
            hashed_password=get_password_hash("correct-horse-battery"),
            full_name="Scenario Schema",
            is_active=True,
            is_superuser=False,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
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
            yield client, headers
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()
        async with admin.connect() as connection:
            await connection.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest.mark.asyncio
async def test_scenario_with_tags_is_created(
    migrated_client: tuple[AsyncClient, dict[str, str]],
) -> None:
    client, headers = migrated_client
    created = await client.post(
        "/api/v1/testing/scenarios",
        headers=headers,
        json={**SCENARIO, "tags": ["smoke", "greeting"]},
    )
    assert created.status_code == 201, created.text
    assert created.json()["tags"] == ["smoke", "greeting"]


@pytest.mark.asyncio
async def test_scenario_without_tags_is_created(
    migrated_client: tuple[AsyncClient, dict[str, str]],
) -> None:
    client, headers = migrated_client
    created = await client.post("/api/v1/testing/scenarios", headers=headers, json=SCENARIO)
    assert created.status_code == 201, created.text
    assert created.json()["tags"] is None


@pytest.mark.asyncio
async def test_tag_of_51_characters_is_rejected_on_create(
    migrated_client: tuple[AsyncClient, dict[str, str]],
) -> None:
    client, headers = migrated_client
    rejected = await client.post(
        "/api/v1/testing/scenarios", headers=headers, json={**SCENARIO, "tags": ["x" * 51]}
    )
    assert rejected.status_code == 422, rejected.text
    assert "at most 50 characters" in rejected.text


@pytest.mark.asyncio
async def test_tag_of_50_characters_is_accepted(
    migrated_client: tuple[AsyncClient, dict[str, str]],
) -> None:
    client, headers = migrated_client
    created = await client.post(
        "/api/v1/testing/scenarios", headers=headers, json={**SCENARIO, "tags": ["x" * 50]}
    )
    assert created.status_code == 201, created.text
    assert created.json()["tags"] == ["x" * 50]


@pytest.mark.asyncio
async def test_tag_of_51_characters_is_rejected_on_update(
    migrated_client: tuple[AsyncClient, dict[str, str]],
) -> None:
    client, headers = migrated_client
    created = await client.post(
        "/api/v1/testing/scenarios", headers=headers, json={**SCENARIO, "tags": ["ok"]}
    )
    assert created.status_code == 201, created.text
    url = f"/api/v1/testing/scenarios/{created.json()['id']}"

    rejected = await client.put(url, headers=headers, json={"tags": ["x" * 51]})
    assert rejected.status_code == 422, rejected.text
    assert "at most 50 characters" in rejected.text
    kept = await client.get(url, headers=headers)
    assert kept.json()["tags"] == ["ok"]
