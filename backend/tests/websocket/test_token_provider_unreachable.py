"""When the model provider cannot be reached, the token routes say 503, not 500.

A 500 reads as a bug in this service and pages someone; an unreachable provider
is an outage elsewhere. The body is a fixed sentence: it never carries the
exception's text, which can name the host or echo request details.
"""

from __future__ import annotations

from typing import Any, Self

import httpx
import pytest
import structlog

from app.core.config import settings
from tests.test_api.test_tenant_isolation import (  # noqa: F401
    PLATFORM_KEY,
    WORKSPACE_KEY,
    World,
    _store_key,
    world,
)
from tests.websocket.test_embed_token_lease import PER_IP, _token
from tests.websocket.test_security_leftovers import env  # noqa: F401

NEUTRAL = "The voice provider is unavailable right now"


async def _unreachable(*_: Any, **__: Any) -> Any:
    raise httpx.ConnectError("dial tcp: lookup provider.invalid: sk-leaky-detail")


@pytest.mark.asyncio
async def test_embed_token_is_503_with_a_neutral_body_when_the_provider_is_down(
    env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.embed.post_client_secret", _unreachable)
    agent = env["owner"]["agent"]

    with structlog.testing.capture_logs() as logs:
        response = await _token(agent)

    assert response.status_code == 503
    assert response.json() == {"detail": NEUTRAL}
    assert "sk-leaky-detail" not in response.text
    failure = next(entry for entry in logs if entry["event"] == "openai_token_request_error")
    assert failure["error_type"] == "ConnectError"
    assert "sk-leaky-detail" not in str(logs)


@pytest.mark.asyncio
async def test_embed_token_gives_its_lease_back_when_the_provider_is_down(
    env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent = env["owner"]["agent"]
    with monkeypatch.context() as m:
        m.setattr("app.api.embed.post_client_secret", _unreachable)
        for _ in range(PER_IP + 1):
            assert (await _token(agent)).status_code == 503

    assert (await _token(agent)).status_code == 200


@pytest.mark.asyncio
async def test_dashboard_token_is_503_with_a_neutral_body_when_the_provider_is_down(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.realtime.post_client_secret", _unreachable)
    monkeypatch.setattr(settings, "OPENAI_API_KEY", PLATFORM_KEY)
    await _store_key(world, world.alice, WORKSPACE_KEY, workspace_id=world.alice.workspace.id)

    with structlog.testing.capture_logs() as logs:
        response = await world.client.get(
            f"/api/v1/realtime/token/{world.alice.agent.id}", headers=world.alice.headers
        )

    assert response.status_code == 503
    assert response.json() == {"detail": NEUTRAL}
    assert "sk-leaky-detail" not in str(logs)
    assert WORKSPACE_KEY not in str(logs)
    failure = next(entry for entry in logs if entry["event"] == "openai_token_request_error")
    assert failure["error_type"] == "ConnectError"


class _DeadClient:
    """Stands in for the provider call's own client, not the test client."""

    def __init__(self, *_: Any, **__: Any) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    post = staticmethod(_unreachable)


@pytest.mark.asyncio
async def test_dashboard_webrtc_session_is_503_when_the_provider_is_down(
    world: World,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.api.realtime.httpx.AsyncClient", _DeadClient)
    await _store_key(world, world.alice, WORKSPACE_KEY, workspace_id=world.alice.workspace.id)

    with structlog.testing.capture_logs() as logs:
        response = await world.client.post(
            f"/api/v1/realtime/session/{world.alice.agent.id}",
            params={"workspace_id": str(world.alice.workspace.id)},
            headers={**world.alice.headers, "content-type": "application/sdp"},
            content=b"v=0\r\n",
        )

    assert response.status_code == 503
    assert response.json() == {"detail": NEUTRAL}
    assert "sk-leaky-detail" not in str(logs)
    assert WORKSPACE_KEY not in str(logs)
    failure = next(entry for entry in logs if entry["event"] == "openai_request_error")
    assert failure["error_type"] == "ConnectError"
