"""/health/detailed and /health/loop-lag need the /metrics token; db/redis say only a status."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

TOKEN = "scrape-secret"
GATED = ("/health/detailed", "/health/loop-lag")


class _Redis:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail

    async def ping(self) -> None:
        if self.fail:
            raise ConnectionError("Error connecting to redis.internal.invalid:6379")


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "METRICS_TOKEN", TOKEN)
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=OperationalError("SELECT 1", {}, Exception("x")))

    async def override_db() -> Any:
        yield session

    async def override_redis() -> _Redis:
        return _Redis(fail=True)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_redis] = override_redis
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="https://voice.example.com"
        ) as c:
            yield c
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_redis, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", GATED)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": TOKEN + "x"}],
)
async def test_gated_endpoints_404_without_the_token(
    client: AsyncClient, path: str, headers: dict[str, str]
) -> None:
    response = await client.get(path, headers=headers)
    assert response.status_code == 404
    assert "pid" not in response.text
    assert "features" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", GATED)
async def test_gated_endpoints_404_when_no_token_configured(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(settings, "METRICS_TOKEN", None)
    response = await client.get(path, headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_loop_lag_answers_with_the_token(client: AsyncClient) -> None:
    response = await client.get("/health/loop-lag", headers={"Authorization": f"Bearer {TOKEN}"})
    assert response.status_code == 200
    assert "pid" in response.json()


@pytest.mark.asyncio
async def test_detailed_answers_with_the_token(client: AsyncClient) -> None:
    response = await client.get("/health/detailed", headers={"Authorization": f"Bearer {TOKEN}"})
    # db and redis are both failing in this fixture: degraded, but past the gate.
    assert response.status_code == 503
    assert "features" in response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health", "/health/live"])
async def test_probes_stay_public(client: AsyncClient, path: str) -> None:
    assert (await client.get(path)).status_code == 200


@pytest.mark.asyncio
async def test_ready_stays_public(client: AsyncClient) -> None:
    # 503 because the fixture's db fails; the point is it is not a 404.
    assert (await client.get("/health/ready")).status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/health/db", "/health/redis"])
async def test_db_and_redis_failure_body_is_only_a_status(client: AsyncClient, path: str) -> None:
    response = await client.get(path)
    assert response.status_code == 503
    for leak in ("OperationalError", "ConnectionError", "Error", "redis.internal", "SELECT"):
        assert leak not in response.text
    assert response.json()["status"] == "unhealthy"
