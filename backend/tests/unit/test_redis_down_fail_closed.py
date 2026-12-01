"""With Redis down, the security-relevant guards refuse in production.

Production is ``DEBUG`` off (the suite runs that way on purpose). Each test
replaces the store with one that raises, no network involved.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
import structlog

from app.core import embed_key_limit, embed_session_limit
from app.core.config import settings
from app.core.proxy import warn_if_proxy_unset
from app.monitoring.metrics import REDIS_FAIL_CLOSED_REFUSALS

if TYPE_CHECKING:
    from httpx import AsyncClient

AGENT = "00000000-0000-0000-0000-000000000001"
VISITOR = "203.0.113.7"


def _refusals(guard: str) -> float:
    return float(REDIS_FAIL_CLOSED_REFUSALS.labels(guard=guard)._value.get())


class _BrokenLimiterStorage:
    """Stands in for slowapi's Redis storage when Redis is unreachable."""

    def check(self) -> bool:
        raise ConnectionError("redis is down")

    def reset(self) -> None:  # the suite's autouse limiter reset runs on teardown
        return None

    def __getattr__(self, name: str) -> Any:
        raise ConnectionError("redis is down")


async def _down() -> Any:
    raise ConnectionError("redis is down")


@pytest.fixture
def production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DEBUG", False)


class TestLoginRateLimit:
    @pytest.mark.asyncio
    async def test_login_is_refused_with_503_when_the_limiter_store_is_down(
        self, test_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, production: None
    ) -> None:
        from app.core.limiter import limiter

        monkeypatch.setattr(limiter, "_storage", _BrokenLimiterStorage())
        before = _refusals("rate_limit")

        response = await test_client.post(
            "/api/v1/auth/login", data={"username": "a@example.com", "password": "x"}
        )

        assert response.status_code == 503
        assert response.headers["retry-after"] == "15"
        assert _refusals("rate_limit") == before + 1

    @pytest.mark.asyncio
    async def test_register_is_refused_too(
        self, test_client: AsyncClient, monkeypatch: pytest.MonkeyPatch, production: None
    ) -> None:
        from app.core.limiter import limiter

        monkeypatch.setattr(limiter, "_storage", _BrokenLimiterStorage())

        response = await test_client.post(
            "/api/v1/auth/register",
            json={"email": "b@example.com", "password": "Passw0rd!long-enough", "username": "b"},
        )

        assert response.status_code == 503

    @pytest.mark.asyncio
    async def test_debug_keeps_the_per_worker_fallback(
        self, test_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.limiter import limiter

        monkeypatch.setattr(settings, "DEBUG", True)
        monkeypatch.setattr(limiter, "_storage", _BrokenLimiterStorage())

        response = await test_client.post(
            "/api/v1/auth/login", data={"username": "a@example.com", "password": "x"}
        )

        assert response.status_code == 401

    @pytest.mark.asyncio
    async def test_a_healthy_store_still_serves_login(
        self, test_client: AsyncClient, production: None
    ) -> None:
        response = await test_client.post(
            "/api/v1/auth/login", data={"username": "a@example.com", "password": "x"}
        )

        assert response.status_code == 401


class TestEmbedGuards:
    @pytest.mark.asyncio
    async def test_mint_is_refused_and_counted(
        self, monkeypatch: pytest.MonkeyPatch, production: None
    ) -> None:
        monkeypatch.setattr(embed_key_limit, "_store", _down)
        before = _refusals("embed_key")

        decision = await embed_key_limit.reserve_embed_key(AGENT, VISITOR)

        assert not decision.allowed
        assert decision.store_unavailable
        assert _refusals("embed_key") == before + 1

    @pytest.mark.asyncio
    async def test_session_slot_is_refused_and_counted(
        self, monkeypatch: pytest.MonkeyPatch, production: None
    ) -> None:
        monkeypatch.setattr(embed_session_limit, "_store", _down)
        before = _refusals("embed_session")

        slot = await embed_session_limit.acquire_session_slot(AGENT, VISITOR, lapse_in=60)

        assert not slot.allowed
        assert slot.store_unavailable
        assert _refusals("embed_session") == before + 1


class TestTrustedProxyWarning:
    def test_unset_in_production_warns(self) -> None:
        with structlog.testing.capture_logs() as logs:
            assert warn_if_proxy_unset(None, debug=False) is True
            assert warn_if_proxy_unset("  ", debug=False) is True

        assert [e["event"] for e in logs] == ["trusted_proxy_ips_unset"] * 2
        assert logs[0]["log_level"] == "warning"

    def test_set_or_debug_is_quiet(self) -> None:
        assert warn_if_proxy_unset("10.0.0.0/24", debug=False) is False
        assert warn_if_proxy_unset(None, debug=True) is False
