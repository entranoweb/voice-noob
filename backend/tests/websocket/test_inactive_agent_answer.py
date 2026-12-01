"""A number whose agent is switched off is answered like a number with no agent.

Before: the signed answer webhook returned a ``<Stream>`` document and wrote a
``ringing`` row for an inactive agent; the stream door then closed 4003, so the
caller heard silence and the row stayed ``ringing`` forever.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid
from typing import Any
from urllib.parse import quote

import fakeredis
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.user import User

AGENT_NUMBER = "+447700900123"
CALLER_NUMBER = "+447700900456"
TWILIO_TOKEN = "twilio-auth-token-for-inactive-tests"
BASE = "https://voice.example.com"


def _form(params: dict[str, str]) -> bytes:
    return "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items()).encode()


@pytest_asyncio.fixture
async def env(test_engine: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    session_maker = async_sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_maker() as session:
        user = User(
            email=f"inactive-{uuid.uuid4().hex[:8]}@example.com",
            hashed_password="x",  # noqa: S106
            full_name="Inactive Test",
            is_active=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        session.add(
            Agent(
                id=uuid.uuid4(),
                user_id=user.id,
                name="Switched Off",
                system_prompt="You are a receptionist.",
                is_active=False,
                voice="shimmer",
                language="en",
                enabled_tools=[],
                enable_transcript=True,
                pricing_tier="starter",
                phone_number_id=AGENT_NUMBER,
            )
        )
        await session.commit()

    key = Ed25519PrivateKey.generate()
    public = base64.b64encode(
        key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    monkeypatch.setattr(settings, "TELNYX_PUBLIC_KEY", public)
    monkeypatch.setattr(settings, "TWILIO_AUTH_TOKEN", TWILIO_TOKEN)
    monkeypatch.setattr(settings, "PUBLIC_URL", BASE)
    monkeypatch.setattr(settings, "DEBUG", False)
    monkeypatch.setattr(settings, "ALLOW_UNSIGNED_WEBHOOKS", False)

    redis = fakeredis.FakeAsyncRedis(decode_responses=True)

    async def override_get_db() -> Any:
        async with session_maker() as session:
            yield session

    async def override_get_redis() -> Any:
        return redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    try:
        yield {"key": key, "session_maker": session_maker}
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


async def _rows(env: dict[str, Any]) -> int:
    async with env["session_maker"]() as session:
        return int(await session.scalar(select(func.count()).select_from(CallRecord)) or 0)


def _params(call_id: str) -> dict[str, str]:
    return {
        "CallSid": call_id,
        "From": CALLER_NUMBER,
        "To": AGENT_NUMBER,
        "CallStatus": "ringing",
        "Direction": "inbound",
    }


def _assert_spoken_hangup(text: str) -> None:
    assert "<Stream" not in text
    assert "token=" not in text
    assert "<Say>" in text
    assert "<Hangup/>" in text


@pytest.mark.asyncio
async def test_telnyx_inactive_agent_gets_spoken_hangup_and_no_row(env: dict[str, Any]) -> None:
    body = _form(_params("v3:inactive-agent-call"))
    ts = str(int(time.time()))
    sig = env["key"].sign(f"{ts}|".encode() + body)
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "telnyx-signature-ed25519": base64.b64encode(sig).decode(),
        "telnyx-timestamp": ts,
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as client:
        response = await client.post("/webhooks/telnyx/voice", content=body, headers=headers)

    assert response.status_code == 200
    _assert_spoken_hangup(response.text)
    assert await _rows(env) == 0


@pytest.mark.asyncio
async def test_twilio_inactive_agent_gets_spoken_hangup_and_no_row(env: dict[str, Any]) -> None:
    params = _params("CAinactiveagentcall")
    data = BASE + "/webhooks/twilio/voice" + "".join(f"{k}{v}" for k, v in sorted(params.items()))
    digest = hmac.new(TWILIO_TOKEN.encode(), data.encode(), hashlib.sha1).digest()
    headers = {
        "content-type": "application/x-www-form-urlencoded",
        "X-Twilio-Signature": base64.b64encode(digest).decode(),
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as client:
        response = await client.post(
            "/webhooks/twilio/voice", content=_form(params), headers=headers
        )

    assert response.status_code == 200
    _assert_spoken_hangup(response.text)
    assert await _rows(env) == 0
