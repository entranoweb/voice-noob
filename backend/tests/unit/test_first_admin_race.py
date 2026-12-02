"""Two workers starting together on an empty database must both come up cleanly."""

from __future__ import annotations

import asyncio
import os
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.first_admin import ensure_first_admin
from app.models.user import User

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="needs PostgreSQL: SQLite serialises writers so the race cannot happen",
)


@pytest.mark.asyncio
async def test_two_workers_creating_the_first_admin_both_succeed(
    test_engine: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "DEBUG", True)
    monkeypatch.setattr(settings, "ADMIN_EMAIL", "owner@example.com")
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", "a-long-password-of-our-own")
    factory = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def worker() -> None:
        async with factory() as db:
            await ensure_first_admin(db)

    # Hold both workers at the empty-table check until each has read it, so
    # both go on to insert, as two gunicorn workers booting together do.
    arrived = 0
    both_read = asyncio.Event()
    real_execute = AsyncSession.execute

    async def execute(self: AsyncSession, statement: Any, *a: Any, **kw: Any) -> Any:
        nonlocal arrived
        result = await real_execute(self, statement, *a, **kw)
        if "count" in str(statement).lower() and "users" in str(statement).lower():
            arrived += 1
            if arrived >= 2:
                both_read.set()
            await asyncio.wait_for(both_read.wait(), timeout=10)
        return result

    monkeypatch.setattr(AsyncSession, "execute", execute)

    # Neither call may raise: the loser treats the unique violation as
    # "already created by another worker".
    await asyncio.gather(worker(), worker())

    monkeypatch.setattr(AsyncSession, "execute", real_execute)
    async with factory() as db:
        count = (await db.execute(select(func.count(User.id)))).scalar()
    assert count == 1
