"""Saving an embed allow-list that still contains entries stored before the validator.

Entries saved before the host-only validator existed (a URL, a path, a port) are
still in the database. Sending the list back with one of them removed must work
one entry at a time, while an entry that is new to the list stays strictly checked.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

import pytest

from app.models.agent import Agent

if TYPE_CHECKING:
    from httpx import AsyncClient

    from app.models.user import User

pytestmark = pytest.mark.asyncio

LEGACY_A = "https://old-a.example/path"
LEGACY_B = "old-b.example:8443"
VALID = "shop.example.com"


async def _agent(user: User, session: Any, domains: list[str]) -> Agent:
    agent = Agent(
        id=uuid.uuid4(),
        user_id=user.id,
        name="Embed agent",
        system_prompt="You answer the phone.",
        pricing_tier="balanced",
        enabled_tools=[],
        enable_transcript=True,
        allowed_domains=domains,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


async def _patch(client: AsyncClient, agent: Agent, domains: list[str]) -> Any:
    return await client.patch(f"/api/v1/agents/{agent.id}/embed", json={"allowed_domains": domains})


async def test_legacy_invalid_entries_can_be_removed_one_at_a_time(
    authenticated_test_client: tuple[AsyncClient, User], test_session: Any
) -> None:
    client, user = authenticated_test_client
    agent = await _agent(user, test_session, [LEGACY_A, LEGACY_B, VALID])

    first = await _patch(client, agent, [LEGACY_B, VALID])
    assert first.status_code == 200, first.text
    assert first.json()["allowed_domains"] == [LEGACY_B, VALID]

    second = await _patch(client, agent, [VALID])
    assert second.status_code == 200, second.text
    assert second.json()["allowed_domains"] == [VALID]


async def test_a_new_invalid_entry_is_still_refused_even_beside_legacy_ones(
    authenticated_test_client: tuple[AsyncClient, User], test_session: Any
) -> None:
    client, user = authenticated_test_client
    agent = await _agent(user, test_session, [LEGACY_A, VALID])

    response = await _patch(client, agent, [LEGACY_A, VALID, "https://new.example/x"])

    assert response.status_code == 422
    assert "Allowed domain" in response.text
    await test_session.refresh(agent)
    assert agent.allowed_domains == [LEGACY_A, VALID]


async def test_a_legacy_entry_cannot_be_introduced_by_a_list_that_never_stored_it(
    authenticated_test_client: tuple[AsyncClient, User], test_session: Any
) -> None:
    client, user = authenticated_test_client
    agent = await _agent(user, test_session, [VALID])

    response = await _patch(client, agent, [VALID, LEGACY_A])

    assert response.status_code == 422


async def test_new_valid_entries_are_still_normalised(
    authenticated_test_client: tuple[AsyncClient, User], test_session: Any
) -> None:
    client, user = authenticated_test_client
    agent = await _agent(user, test_session, [LEGACY_A])

    response = await _patch(client, agent, [LEGACY_A, " Other.Example.COM "])

    assert response.status_code == 200, response.text
    assert response.json()["allowed_domains"] == [LEGACY_A, "other.example.com"]
