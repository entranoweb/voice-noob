"""``/token`` is the path the shipped widget uses, so it holds the concurrency cap.

The hourly counts bound how many keys are minted, not how many sessions run at
once. Each key opens a WebRTC session straight to the provider that nothing here
can end, so a lease is taken per key and lapses after the longest session.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from app.core.config import settings
from app.core.embed_session_limit import acquire_session_slot
from tests.websocket.test_security_leftovers import (
    CUSTOMER,
    _client,
    _FakeOpenAI,
    env,  # noqa: F401
)

if TYPE_CHECKING:
    import httpx

PER_IP = 3  # the default EMBED_SESSIONS_PER_IP_PER_AGENT


async def _token(agent: Any, **headers: str) -> httpx.Response:
    async with _client() as client:
        return await client.post(
            f"/api/public/embed/{agent.public_id}/token",
            headers={"origin": CUSTOMER, **headers},
        )


async def _end(agent: Any, token: str) -> httpx.Response:
    async with _client() as client:
        return await client.post(
            f"/api/public/embed/{agent.public_id}/end",
            headers={"origin": CUSTOMER},
            json={"session_token": token},
        )


@pytest.mark.asyncio
async def test_one_address_cannot_hold_more_than_the_cap_of_open_keys(
    env: dict[str, Any],  # noqa: F811
) -> None:
    agent = env["owner"]["agent"]
    for _ in range(PER_IP):
        assert (await _token(agent)).status_code == 200

    refused = await _token(agent)

    assert refused.status_code == 429, "the cap+1th concurrent key from one address was minted"
    assert int(refused.headers["retry-after"]) >= 1
    assert "voice conversations" in refused.json()["detail"]
    assert len(_FakeOpenAI.requests) == PER_IP


@pytest.mark.asyncio
async def test_ending_a_session_frees_its_lease(env: dict[str, Any]) -> None:  # noqa: F811
    agent = env["owner"]["agent"]
    tokens = []
    for _ in range(PER_IP):
        tokens.append((await _token(agent)).json()["session_token"])
    assert (await _token(agent)).status_code == 429

    ended = await _end(agent, tokens[0])
    assert ended.status_code == 204
    assert (await _token(agent)).status_code == 200
    # Ending twice frees nothing more.
    assert (await _end(agent, tokens[0])).status_code == 204
    assert (await _token(agent)).status_code == 429


@pytest.mark.asyncio
async def test_a_forged_end_frees_nothing(env: dict[str, Any]) -> None:  # noqa: F811
    agent = env["owner"]["agent"]
    for _ in range(PER_IP):
        await _token(agent)

    forged = await _end(agent, "not-a-session.token")

    assert forged.status_code == 401
    assert (await _token(agent)).status_code == 429


@pytest.mark.asyncio
async def test_a_refused_provider_call_gives_the_lease_back(
    env: dict[str, Any],  # noqa: F811
) -> None:
    agent = env["owner"]["agent"]
    _FakeOpenAI.refuse = True
    for _ in range(PER_IP + 2):
        assert (await _token(agent)).status_code == 502
    _FakeOpenAI.refuse = False

    assert (await _token(agent)).status_code == 200


@pytest.mark.asyncio
async def test_the_agent_wide_cap_refuses_other_addresses(
    env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMBED_SESSIONS_PER_AGENT", 2)
    monkeypatch.setattr("app.api.embed.get_remote_address", lambda _r: "203.0.113.1")
    agent = env["owner"]["agent"]
    assert (await _token(agent)).status_code == 200
    monkeypatch.setattr("app.api.embed.get_remote_address", lambda _r: "203.0.113.2")
    assert (await _token(agent)).status_code == 200
    monkeypatch.setattr("app.api.embed.get_remote_address", lambda _r: "203.0.113.3")

    refused = await _token(agent)

    assert refused.status_code == 429
    assert "busy" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_a_refusal_does_not_use_up_the_hourly_allowance(
    env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refused at the cap, then freed: the refusals did not count as mints."""
    monkeypatch.setattr(settings, "EMBED_KEYS_PER_IP_PER_AGENT_PER_HOUR", PER_IP + 1)
    agent = env["owner"]["agent"]
    tokens = [(await _token(agent)).json()["session_token"] for _ in range(PER_IP)]
    for _ in range(5):
        assert (await _token(agent)).status_code == 429
    await _end(agent, tokens[0])

    assert (await _token(agent)).status_code == 200


@pytest.mark.asyncio
async def test_token_fails_closed_when_the_slot_store_is_down(
    env: dict[str, Any],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _down() -> Any:
        message = "redis down"
        raise ConnectionError(message)

    monkeypatch.setattr("app.core.embed_session_limit._store", _down)

    response = await _token(env["owner"]["agent"])

    assert response.status_code == 503
    assert not _FakeOpenAI.requests


class _CancelAfterExecute:
    """A store whose transaction is cancelled right after it ran."""

    def __init__(self, real: Any) -> None:
        self._real = real

    def pipeline(self, **kwargs: Any) -> Any:
        real = self._real.pipeline(**kwargs)

        class _Pipe:
            async def __aenter__(self_inner) -> Any:  # noqa: N805
                return await real.__aenter__()

            async def __aexit__(self_inner, *exc: object) -> None:  # noqa: N805
                await real.__aexit__(*exc)
                raise asyncio.CancelledError

        return _Pipe()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


@pytest.mark.asyncio
async def test_a_cancelled_acquire_leaves_no_ownerless_slot(
    embed_session_limit_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _store() -> Any:
        return _CancelAfterExecute(embed_session_limit_store)

    monkeypatch.setattr("app.core.embed_session_limit._store", _store)

    with pytest.raises(asyncio.CancelledError):
        await acquire_session_slot("agent-1", "203.0.113.7", lapse_in=900)

    assert await embed_session_limit_store.zcard("embed-session-slots:agent:agent-1") == 0


@pytest.mark.asyncio
async def test_a_cancelled_lease_acquire_gives_the_hourly_count_back(
    env: dict[str, Any],  # noqa: F811
    embed_key_limit_store: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _cancelled(*_a: Any, **_k: Any) -> Any:
        raise asyncio.CancelledError

    monkeypatch.setattr("app.api.embed.acquire_session_slot", _cancelled)

    # The ASGI stack may re-raise it as another error; either way the request died.
    with pytest.raises(BaseException):  # noqa: B017, PT011
        await _token(env["owner"]["agent"])

    keys = [k async for k in embed_key_limit_store.scan_iter("embed-key-mint:*")]
    assert keys, "the hourly count was never taken, so this test checks nothing"
    assert [await embed_key_limit_store.get(k) for k in keys] == ["0"] * len(keys)
