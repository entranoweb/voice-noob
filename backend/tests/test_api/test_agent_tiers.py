"""Only tiers that have a voice engine can be set on an agent through the API."""

from typing import Any

import pytest
from httpx import AsyncClient

from app.models.user import User

BODY = {"name": "Reception", "system_prompt": "Be helpful to callers."}


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["premium", "premium-mini"])
async def test_an_engine_tier_can_be_created(
    authenticated_test_client: tuple[AsyncClient, User], tier: str
) -> None:
    client, _user = authenticated_test_client
    created = await client.post("/api/v1/agents", json={**BODY, "pricing_tier": tier})
    assert created.status_code == 201, created.text
    assert created.json()["pricing_tier"] == tier


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["balanced", "budget"])
async def test_a_tier_without_an_engine_is_refused_on_create(
    authenticated_test_client: tuple[AsyncClient, User], tier: str
) -> None:
    client, _user = authenticated_test_client
    refused = await client.post("/api/v1/agents", json={**BODY, "pricing_tier": tier})
    assert refused.status_code == 422
    message = refused.json()["detail"][0]["msg"]
    assert tier in message
    assert "no voice engine" in message
    assert "premium-mini, premium" in message


@pytest.mark.asyncio
async def test_an_unknown_tier_is_refused(
    authenticated_test_client: tuple[AsyncClient, User],
) -> None:
    client, _user = authenticated_test_client
    refused = await client.post("/api/v1/agents", json={**BODY, "pricing_tier": "platinum"})
    assert refused.status_code == 422
    assert "Unknown pricing tier" in refused.json()["detail"][0]["msg"]


@pytest.mark.asyncio
async def test_an_agent_cannot_be_moved_to_a_tier_without_an_engine(
    authenticated_test_client: tuple[AsyncClient, User],
) -> None:
    client, _user = authenticated_test_client
    created = await client.post("/api/v1/agents", json={**BODY, "pricing_tier": "premium-mini"})
    agent_id = created.json()["id"]

    refused = await client.put(f"/api/v1/agents/{agent_id}", json={"pricing_tier": "balanced"})
    assert refused.status_code == 422
    assert "no voice engine" in refused.json()["detail"][0]["msg"]

    moved = await client.put(f"/api/v1/agents/{agent_id}", json={"pricing_tier": "premium"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["pricing_tier"] == "premium"


@pytest.mark.asyncio
async def test_an_agent_already_on_such_a_tier_stays_editable_and_unchanged(
    authenticated_test_client: tuple[AsyncClient, User], create_test_agent: Any
) -> None:
    """Rows from before the check keep their tier; an edit that leaves it out keeps it."""
    client, user = authenticated_test_client
    legacy = await create_test_agent(user.id, pricing_tier="balanced")

    renamed = await client.put(f"/api/v1/agents/{legacy.id}", json={"name": "Renamed"})
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["pricing_tier"] == "balanced"

    # It can be moved onto a tier that works.
    moved = await client.put(f"/api/v1/agents/{legacy.id}", json={"pricing_tier": "premium"})
    assert moved.status_code == 200, moved.text
    assert moved.json()["pricing_tier"] == "premium"
