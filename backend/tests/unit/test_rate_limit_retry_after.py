"""A 429 from the rate limiter says when to come back.

slowapi's stock handler only adds ``Retry-After`` when ``headers_enabled`` is
on, and that switch makes every limited route require a ``response`` parameter,
so the handler here adds the one header and nothing else.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import get_db
from app.main import app

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

LOGIN_LIMIT = 10  # "10/minute" on POST /api/v1/auth/login


@pytest_asyncio.fixture
async def client(test_engine: Any) -> AsyncGenerator[AsyncClient, None]:
    maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)


async def _login(client: AsyncClient) -> Any:
    return await client.post(
        "/api/v1/auth/login",
        data={"username": "nobody@example.com", "password": "not-a-real-password"},
    )


@pytest.mark.asyncio
async def test_login_429_carries_a_retry_after_within_the_window(client: AsyncClient) -> None:
    statuses = [(await _login(client)).status_code for _ in range(LOGIN_LIMIT)]
    assert set(statuses) == {401}

    limited = await _login(client)

    assert limited.status_code == 429
    assert "retry-after" in limited.headers, "429 gave no Retry-After"
    retry_after = int(limited.headers["retry-after"])
    assert 1 <= retry_after <= 60


@pytest.mark.asyncio
async def test_an_answer_that_is_not_limited_has_no_retry_after(client: AsyncClient) -> None:
    response = await _login(client)

    assert response.status_code == 401
    assert "retry-after" not in response.headers
