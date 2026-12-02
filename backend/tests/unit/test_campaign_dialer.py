"""The campaign dialer against a real Postgres.

Mocks cannot show these: the cap and the claim are row locks and commits, so the
tests need a database that enforces them (``TEST_DATABASE_URL``).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, quote, urlsplit

import fakeredis
import httpx
import pytest
import pytest_asyncio
import requests
import structlog
import structlog.testing
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from twilio.base.exceptions import TwilioRestException

from app.api import telephony
from app.core.config import settings
from app.db.redis import get_redis
from app.db.session import get_db
from app.main import app
from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.campaign import Campaign, CampaignContact, CampaignContactStatus
from app.models.contact import Contact
from app.models.user import User
from app.models.workspace import Workspace
from app.services import call_admission, call_registry
from app.services.campaign_worker import CampaignWorker
from app.services.telephony.base import CallInfo, CallStatus
from app.services.telephony.telnyx_service import TelnyxConfigError, TelnyxService
from app.services.telephony.twilio_service import TwilioTimeoutError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

pytestmark = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="needs Postgres (TEST_DATABASE_URL)"
)

CALLING = CampaignContactStatus.CALLING.value
PENDING = CampaignContactStatus.PENDING.value
FAILED = CampaignContactStatus.FAILED.value


class Crash(BaseException):
    """The process dying mid-call: not an Exception, so no handler can absorb it."""


class FakeTelephony:
    def __init__(
        self,
        *,
        error: BaseException | None = None,
        delay: float = 0.0,
        crash: bool = False,
        call_id: str | None = None,
    ) -> None:
        self.call_id = call_id
        self.error = error
        self.delay = delay
        self.crash = crash
        self.dials = 0
        self.last: dict[str, Any] = {}

    async def initiate_call(self, **kwargs: Any) -> CallInfo:
        self.dials += 1
        self.last = kwargs
        await asyncio.sleep(self.delay)
        if self.crash:
            raise Crash
        if self.error:
            raise self.error
        call_id = f"carrier-{self.dials}" if self.call_id is None else self.call_id
        return CallInfo(call_id=call_id, status=CallStatus.INITIATED)


def as_telnyx(fake: FakeTelephony) -> Any:
    """The same fake, but a TelnyxService to the worker (it picks the provider by type)."""
    service = MagicMock(spec=TelnyxService)
    service.initiate_call = fake.initiate_call
    service.close = AsyncMock()
    return service


@pytest.fixture(autouse=True)
def _no_admission_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 0)


@pytest.fixture
def factory(test_engine: Any) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(test_engine, expire_on_commit=False, autoflush=False)


async def _seed(
    factory: async_sessionmaker[AsyncSession],
    *,
    contacts: int,
    max_concurrent: int = 5,
    max_attempts: int = 3,
) -> uuid.UUID:
    async with factory() as db:
        user = User(
            email="dialer@example.test",
            hashed_password="not-a-real-hash",  # noqa: S106
            full_name="T",
            is_active=True,
        )
        db.add(user)
        await db.flush()
        owner = uuid.uuid4()
        workspace = Workspace(id=uuid.uuid4(), name="w", user_id=user.id, settings={})
        agent = Agent(
            id=uuid.uuid4(),
            user_id=user.id,
            name="a",
            system_prompt="p",
            pricing_tier="balanced",
        )
        db.add_all([workspace, agent])
        await db.flush()
        campaign = Campaign(
            id=uuid.uuid4(),
            user_id=owner,
            workspace_id=workspace.id,
            agent_id=agent.id,
            name="c",
            status="running",
            from_phone_number="+447700900002",
            calls_per_minute=600,
            max_concurrent_calls=max_concurrent,
            max_attempts_per_contact=max_attempts,
            retry_delay_minutes=7,
        )
        db.add(campaign)
        await db.flush()
        for i in range(contacts):
            contact = Contact(
                user_id=user.id, first_name=f"n{i}", phone_number=f"+4477009001{i:02d}"
            )
            db.add(contact)
            await db.flush()
            db.add(CampaignContact(campaign_id=campaign.id, contact_id=contact.id, priority=0))
        await db.commit()
        return campaign.id


async def _pass(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID, service: FakeTelephony
) -> None:
    """One dialer pass, as one gunicorn worker would run it."""
    worker = CampaignWorker("https://example.test")

    async def _service(*_: Any) -> FakeTelephony:
        return service

    worker._get_telephony_service = _service  # type: ignore[method-assign,assignment]
    async with factory() as db:
        campaign = (
            await db.execute(select(Campaign).where(Campaign.id == campaign_id))
        ).scalar_one()
        await worker._process_campaign(campaign, db)


async def _contacts(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID
) -> list[CampaignContact]:
    async with factory() as db:
        rows = await db.execute(
            select(CampaignContact)
            .where(CampaignContact.campaign_id == campaign_id)
            .order_by(CampaignContact.created_at)
        )
        return list(rows.scalars().all())


async def _records(factory: async_sessionmaker[AsyncSession]) -> list[CallRecord]:
    async with factory() as db:
        rows = await db.execute(select(CallRecord).order_by(CallRecord.created_at))
        return list(rows.scalars().all())


async def _campaign(factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID) -> Campaign:
    async with factory() as db:
        return (await db.execute(select(Campaign).where(Campaign.id == campaign_id))).scalar_one()


async def test_concurrent_passes_do_not_exceed_max_concurrent_calls(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=10, max_concurrent=2)
    service = FakeTelephony(delay=0.3)
    await asyncio.gather(*(_pass(factory, campaign_id, service) for _ in range(4)))
    contacts = await _contacts(factory, campaign_id)
    assert service.dials <= 2
    assert sum(c.status == CALLING for c in contacts) <= 2


async def test_crash_after_dial_does_not_redial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    crashing = FakeTelephony(crash=True)
    with pytest.raises(Crash):
        await _pass(factory, campaign_id, crashing)
    # The next tick, after the process came back.
    again = FakeTelephony()
    await _pass(factory, campaign_id, again)
    assert crashing.dials + again.dials == 1
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING
    assert contact.attempts == 1


async def test_carrier_call_id_is_recorded_after_dial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony())
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING
    assert contact.provider_call_id == "carrier-1"
    assert contact.attempts == 1
    assert (await _campaign(factory, campaign_id)).contacts_called == 1


def _rest_error(status: int) -> TwilioRestException:
    return TwilioRestException(status, "https://api.twilio.test/x", "boom")


def _http_status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://api.carrier.test/calls")
    return httpx.HTTPStatusError(
        "x", request=request, response=httpx.Response(code, request=request)
    )


AMBIGUOUS = [
    pytest.param(TwilioTimeoutError("place the call", ambiguous=True), id="twilio-read-timeout"),
    pytest.param(_rest_error(502), id="twilio-502"),
    pytest.param(_rest_error(503), id="twilio-503"),
    pytest.param(_rest_error(504), id="twilio-504"),
    pytest.param(requests.exceptions.ConnectionError("reset"), id="twilio-connection-error"),
    pytest.param(requests.exceptions.ChunkedEncodingError("cut"), id="twilio-chunked"),
    pytest.param(httpx.ReadTimeout("slow"), id="telnyx-read-timeout"),
    pytest.param(httpx.WriteTimeout("slow"), id="telnyx-write-timeout"),
    pytest.param(httpx.RemoteProtocolError("cut"), id="telnyx-remote-protocol"),
    pytest.param(_http_status(502), id="telnyx-502"),
    pytest.param(_http_status(503), id="telnyx-503"),
    pytest.param(_http_status(504), id="telnyx-504"),
]

DEFINITE = [
    pytest.param(
        TwilioTimeoutError("place the call", ambiguous=False), id="twilio-connect-timeout"
    ),
    pytest.param(_rest_error(400), id="twilio-400"),
    pytest.param(httpx.ConnectTimeout("slow"), id="telnyx-connect-timeout"),
    pytest.param(httpx.ConnectError("refused"), id="telnyx-connect-error"),
    pytest.param(_http_status(400), id="telnyx-400"),
    pytest.param(_http_status(422), id="telnyx-422"),
]


@pytest.mark.parametrize("error", AMBIGUOUS)
async def test_ambiguous_failure_is_not_redialled(
    factory: async_sessionmaker[AsyncSession], error: Exception
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(error=error)
    await _pass(factory, campaign_id, service)
    await _pass(factory, campaign_id, service)
    (contact,) = await _contacts(factory, campaign_id)
    assert service.dials == 1
    assert contact.status == FAILED
    assert contact.last_call_outcome == "initiation_unconfirmed"
    assert contact.next_attempt_at is None
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1


@pytest.mark.parametrize("error", DEFINITE)
async def test_definite_failure_is_retryable_not_spent_silently(
    factory: async_sessionmaker[AsyncSession], error: Exception
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(error=error))
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == PENDING
    assert contact.attempts == 1
    assert contact.last_call_outcome == "initiation_failed"
    assert contact.next_attempt_at is not None
    assert contact.next_attempt_at > datetime.now(UTC)
    assert (await _campaign(factory, campaign_id)).contacts_failed == 0
    (record,) = await _records(factory)
    assert record.ended_at is not None  # nothing was placed: the attempt is closed


async def test_definite_failure_on_last_attempt_fails_the_contact(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1, max_attempts=1)
    await _pass(factory, campaign_id, FakeTelephony(error=_rest_error(400)))
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == FAILED
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1


async def test_a_full_line_defers_the_dial_without_spending_an_attempt(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 1)

    async def full() -> int:
        return 1

    monkeypatch.setattr(call_registry, "get_call_count", full)
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony()
    await _pass(factory, campaign_id, service)
    (contact,) = await _contacts(factory, campaign_id)
    assert service.dials == 0
    assert contact.status == PENDING
    assert contact.attempts == 0


async def _age(
    factory: async_sessionmaker[AsyncSession], campaign_id: uuid.UUID, **values: Any
) -> None:
    async with factory() as db:
        for cc in (
            await db.execute(
                select(CampaignContact).where(CampaignContact.campaign_id == campaign_id)
            )
        ).scalars():
            for key, value in values.items():
                setattr(cc, key, value)
        await db.commit()


async def _sweep(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as db:
        return await CampaignWorker("https://example.test")._sweep_stale_calling(db)


async def test_sweeper_resets_a_stale_calling_contact_with_a_retry_delay(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=2)
    await _pass(factory, campaign_id, FakeTelephony())
    first, second = await _contacts(factory, campaign_id)
    assert first.status == second.status == CALLING
    # One is old, one is recent.
    async with factory() as db:
        old = await db.get(CampaignContact, first.id)
        assert old is not None
        old.last_attempt_at = datetime.now(UTC) - timedelta(hours=3)
        await db.commit()

    assert await _sweep(factory) == 1
    first, second = await _contacts(factory, campaign_id)
    assert first.status == PENDING
    assert first.attempts == 1
    assert first.last_call_outcome == "stale_calling_reset"
    assert first.next_attempt_at is not None
    assert first.next_attempt_at > datetime.now(UTC)
    assert second.status == CALLING


async def test_repeated_crashes_end_in_failed_not_an_endless_redial(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1, max_attempts=3)
    total = 0
    for _ in range(10):
        service = FakeTelephony(crash=True)
        with contextlib.suppress(Crash):
            await _pass(factory, campaign_id, service)
        total += service.dials
        await _age(
            factory,
            campaign_id,
            last_attempt_at=datetime.now(UTC) - timedelta(hours=3),
            next_attempt_at=None,
        )
        await _sweep(factory)
    (contact,) = await _contacts(factory, campaign_id)
    assert total == 3
    assert contact.status == FAILED
    assert contact.last_call_outcome == "stale_calling_exhausted"
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1


async def test_claim_writes_the_call_record_in_the_same_transaction(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    with contextlib.suppress(Crash):
        await _pass(factory, campaign_id, FakeTelephony(crash=True))
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert record.campaign_contact_id == contact.id
    assert record.status == "initiated"
    assert record.direction == "outbound"
    assert record.provider_call_id is None
    assert record.ended_at is None


async def test_a_dial_response_with_no_call_id_is_fine(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(call_id=""))
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert contact.status == CALLING
    assert contact.provider_call_id is None
    assert record.provider_call_id is None
    assert (await _campaign(factory, campaign_id)).contacts_called == 1


async def test_a_returned_call_id_is_not_taken_for_a_carrier_webhook(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony())
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert contact.provider_call_id == "carrier-1"
    assert record.provider_call_id is None  # only a webhook sets it


async def test_sweeper_resets_a_contact_the_carrier_never_reported_and_closes_its_record(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(call_id=""))
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - timedelta(hours=3))
    assert await _sweep(factory) == 1
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert contact.status == PENDING
    assert record.status == "failed"
    assert record.ended_at is not None


async def test_free_capacity_counts_calls_that_have_no_stream_yet(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Room for 3 lines, none in the registry, but two calls dialled and ringing.
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 3)

    async def none_live() -> int:
        return 0

    monkeypatch.setattr(call_registry, "get_call_count_strict", none_live)
    first = await _seed(factory, contacts=2)
    service = FakeTelephony()
    await _pass(factory, first, service)
    assert service.dials == 2
    # A pass for the same campaign again: 2 ringing + 1 free line.
    async with factory() as db:
        for cc in (await db.execute(select(CampaignContact))).scalars():
            cc.status = PENDING  # as if they came back for retry, calls still ringing
        await db.commit()
    await _pass(factory, first, service)
    assert service.dials == 3


async def test_a_pass_claims_no_more_contacts_than_there_are_free_lines(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(call_admission.settings, "MAX_ACTIVE_CALLS_PER_WORKER", 2)

    async def one_live() -> int:
        return 1

    monkeypatch.setattr(call_registry, "get_call_count_strict", one_live)
    campaign_id = await _seed(factory, contacts=6, max_concurrent=6)
    service = FakeTelephony()
    await _pass(factory, campaign_id, service)
    assert service.dials == 1


async def test_cancellation_mid_pass_returns_undialled_claims_without_spending_them(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=3)
    service = FakeTelephony(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await _pass(factory, campaign_id, service)
    contacts = await _contacts(factory, campaign_id)
    by_status = sorted((c.status, c.attempts) for c in contacts)
    # The one being dialled may have gone out and stays CALLING; the others are back.
    assert by_status == [(CALLING, 1), (PENDING, 0), (PENDING, 0)]
    assert len(await _records(factory)) == 1


# --- The whole flow, through the real webhook handlers ---------------------------

BASE = "https://voice.example.com"
TWILIO_TOKEN = "twilio-token-for-dialer-tests"


@pytest_asyncio.fixture
async def hooks(
    factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[dict[str, Any], None]:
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

    async def override_get_db() -> AsyncGenerator[AsyncSession, None]:
        async with factory() as session:
            yield session

    async def override_get_redis() -> Any:
        return redis

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[get_redis] = override_get_redis
    try:
        yield {"key": key}
    finally:
        app.dependency_overrides.clear()
        await redis.aclose()


async def _post(
    carrier: str, hooks: dict[str, Any], path: str, query: str, params: dict[str, str]
) -> Any:
    body = "&".join(f"{k}={quote(v, safe='')}" for k, v in params.items()).encode()
    headers = {"content-type": "application/x-www-form-urlencoded"}
    if carrier == "telnyx":
        ts = str(int(time.time()))
        sig = hooks["key"].sign(f"{ts}|".encode() + body)
        headers["telnyx-signature-ed25519"] = base64.b64encode(sig).decode()
        headers["telnyx-timestamp"] = ts
    else:
        signed = BASE + path + "?" + query + "".join(f"{k}{v}" for k, v in sorted(params.items()))
        digest = hmac.new(TWILIO_TOKEN.encode(), signed.encode(), hashlib.sha1).digest()
        headers["X-Twilio-Signature"] = base64.b64encode(digest).decode()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE) as client:
        return await client.post(f"{path}?{query}", content=body, headers=headers)


async def _query(
    factory: async_sessionmaker[AsyncSession],
    campaign_id: uuid.UUID,
    dialled: FakeTelephony | None = None,
) -> str:
    """The query string the carrier calls back with: the dialled URL's own, so a
    Telnyx dial's ``call_ref`` is included exactly as the worker minted it."""
    (cc,) = await _contacts(factory, campaign_id)
    campaign = await _campaign(factory, campaign_id)
    query = f"agent_id={campaign.agent_id}&campaign_id={campaign.id}&campaign_contact_id={cc.id}"
    if dialled is not None and "status_callback_url" in dialled.last:
        ref = parse_qs(urlsplit(dialled.last["webhook_url"]).query)["call_ref"][0]
        query += f"&call_ref={quote(ref, safe='')}"
    return query


@pytest.mark.parametrize(
    ("carrier", "dial_id"),
    [
        pytest.param("twilio", None, id="twilio-id-in-dial-response"),
        pytest.param("twilio", "", id="twilio-no-id-in-dial-response"),
        pytest.param("telnyx", "", id="telnyx-no-id-in-dial-response"),
    ],
)
async def test_an_answered_and_completed_campaign_call_is_never_redialled(
    factory: async_sessionmaker[AsyncSession],
    hooks: dict[str, Any],
    carrier: str,
    dial_id: str | None,
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(call_id=dial_id if dial_id is not None else "CA1")
    dialler = as_telnyx(service) if carrier == "telnyx" else service
    await _pass(factory, campaign_id, dialler)
    query = await _query(factory, campaign_id, service)
    sid = "CA1" if carrier == "twilio" else "v3:carrier-call-1"

    answered = await _post(carrier, hooks, f"/webhooks/{carrier}/answer", query, {"CallSid": sid})
    assert answered.status_code == 200, answered.text
    # Past the 30 minute sweep-free window of an unheard call, still inside the duration cap the call is still going (no terminal callback yet).
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - timedelta(minutes=35))
    assert await _sweep(factory) == 0
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING
    (record,) = await _records(factory)
    assert record.provider_call_id == sid
    assert record.answered_at is not None

    done = await _post(
        carrier,
        hooks,
        f"/webhooks/{carrier}/status",
        query,
        {"CallSid": sid, "CallStatus": "completed", "CallDuration": "42"},
    )
    assert done.status_code == 200, done.text
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CampaignContactStatus.COMPLETED.value
    assert (await _campaign(factory, campaign_id)).contacts_completed == 1

    # Nothing is left to sweep or to dial again.
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - timedelta(minutes=35))
    assert await _sweep(factory) == 0
    await _pass(factory, campaign_id, dialler)
    assert service.dials == 1


async def test_a_first_webhook_that_is_a_no_answer_callback_finishes_the_attempt(
    factory: async_sessionmaker[AsyncSession], hooks: dict[str, Any]
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(call_id="")
    await _pass(factory, campaign_id, service)
    query = await _query(factory, campaign_id)
    response = await _post(
        "twilio",
        hooks,
        "/webhooks/twilio/status",
        query,
        {"CallSid": "CA9", "CallStatus": "no-answer", "CallDuration": "0"},
    )
    assert response.status_code == 200, response.text
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert record.provider_call_id == "CA9"
    assert record.status == "no_answer"
    # An attempt remains: back to PENDING with the retry delay, not stuck CALLING.
    assert contact.status == PENDING
    assert contact.next_attempt_at is not None


@pytest.mark.parametrize("carrier", ["twilio", "telnyx"])
async def test_an_answered_call_whose_terminal_callback_is_lost_is_closed_not_retried(
    factory: async_sessionmaker[AsyncSession],
    hooks: dict[str, Any],
    carrier: str,
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(call_id="")
    await _pass(factory, campaign_id, as_telnyx(service) if carrier == "telnyx" else service)
    query = await _query(factory, campaign_id, service)
    sid = "CA7" if carrier == "twilio" else "v3:carrier-call-7"
    answered = await _post(carrier, hooks, f"/webhooks/{carrier}/answer", query, {"CallSid": sid})
    assert answered.status_code == 200, answered.text

    cap = timedelta(seconds=settings.CALL_MAX_DURATION_S)
    # Still inside the duration cap plus its margin: the call may be live.
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - cap)
    assert await _sweep(factory) == 0
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING

    # Past it, with no terminal status ever received.
    await _age(
        factory, campaign_id, last_attempt_at=datetime.now(UTC) - cap - timedelta(minutes=11)
    )
    assert await _sweep(factory) == 1
    (contact,) = await _contacts(factory, campaign_id)
    (record,) = await _records(factory)
    assert contact.status == CampaignContactStatus.FAILED.value  # never PENDING
    assert contact.last_call_outcome == "terminal_status_missing"
    assert record.provider_call_id == sid
    assert record.ended_at is not None
    assert record.status == "failed"
    assert record.termination_reason == "unknown"
    assert (await _campaign(factory, campaign_id)).contacts_failed == 1

    # The slot is free and the person is not dialled again.
    assert await _sweep(factory) == 0
    await _pass(factory, campaign_id, service)
    assert service.dials == 1


async def _end_record(factory: async_sessionmaker[AsyncSession], **values: Any) -> None:
    async with factory() as db:
        for record in (await db.execute(select(CallRecord))).scalars():
            for key, value in values.items():
                setattr(record, key, value)
        await db.commit()


@pytest.mark.parametrize(
    ("failed", "contact_status", "outcome"),
    [
        pytest.param(False, "completed", "completed", id="record-completed"),
        pytest.param(True, "failed", "terminal_status_missing", id="record-failed"),
    ],
)
async def test_a_terminal_record_whose_contact_update_failed_does_not_leak_a_slot(
    factory: async_sessionmaker[AsyncSession],
    hooks: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    failed: bool,
    contact_status: str,
    outcome: str,
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(call_id=""))
    query = await _query(factory, campaign_id)
    await _post("twilio", hooks, "/webhooks/twilio/answer", query, {"CallSid": "CA5"})

    async def broken(**_: Any) -> None:
        raise RuntimeError("database went away")

    monkeypatch.setattr(telephony, "update_campaign_contact_from_call", broken)
    async with factory() as db:
        (record,) = (await db.execute(select(CallRecord))).scalars().all()
        assert await telephony.finish_call_from_stream(
            db,
            provider="twilio",
            provider_call_id="CA5",
            agent_id=record.agent_id,
            failed=failed,
            duration_seconds=30,
        )
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CALLING  # the record ended, the contact update was lost

    # Just ended: the normal path may still be about to run, so it is left alone.
    assert await _sweep(factory) == 0
    # Well after, with the contact still CALLING, long before the duration cap.
    await _end_record(factory, ended_at=datetime.now(UTC) - timedelta(minutes=6))
    assert await _sweep(factory) == 1
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == contact_status
    assert contact.last_call_outcome == outcome
    campaign = await _campaign(factory, campaign_id)
    assert (campaign.contacts_completed, campaign.contacts_failed) == (
        (1, 0) if contact_status == "completed" else (0, 1)
    )
    assert await _sweep(factory) == 0


async def test_a_bind_for_another_agents_contact_binds_nothing(
    factory: async_sessionmaker[AsyncSession], hooks: dict[str, Any]
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(call_id=""))
    query = await _query(factory, campaign_id)
    async with factory() as db:
        agent_a = (await db.execute(select(Agent))).scalars().one()
        agent_b = Agent(
            id=uuid.uuid4(),
            user_id=agent_a.user_id,
            name="b",
            system_prompt="p",
            pricing_tier="balanced",
        )
        db.add(agent_b)
        await db.commit()
        b_id, a_id = agent_b.id, agent_a.id
    # Signed for agent B (a real agent, so the signature checks out) but carrying
    # agent A's campaign contact.
    foreign = query.replace(f"agent_id={a_id}", f"agent_id={b_id}")
    assert foreign != query
    response = await _post("twilio", hooks, "/webhooks/twilio/answer", foreign, {"CallSid": "CA6"})
    assert response.status_code == 200, response.text
    (record,) = await _records(factory)
    assert record.provider_call_id is None
    # The right agent still binds it.
    await _post("twilio", hooks, "/webhooks/twilio/answer", query, {"CallSid": "CA6"})
    (record,) = await _records(factory)
    assert record.provider_call_id == "CA6"


async def test_a_late_terminal_callback_cannot_overwrite_the_sweepers_close(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(call_id=""))
    async with factory() as db:
        record = (await db.execute(select(CallRecord))).scalars().one()
        record.provider_call_id = "CA8"
        await db.commit()
    await _age(factory, campaign_id, last_attempt_at=datetime.now(UTC) - timedelta(hours=3))

    class SweepsAfterTheRead:
        """Lets the callback read the contact, then the sweeper closes it, then it writes."""

        def __init__(self, inner: AsyncSession) -> None:
            self.inner = inner
            self.swept = False

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            result = await self.inner.execute(*args, **kwargs)
            if not self.swept:
                self.swept = True
                assert await _sweep(factory) == 1
            return result

        def __getattr__(self, name: str) -> Any:
            return getattr(self.inner, name)

    async with factory() as db:
        record = (await db.execute(select(CallRecord))).scalars().one()
        await telephony.update_campaign_contact_from_call(
            record,
            "completed",
            42,
            SweepsAfterTheRead(db),  # type: ignore[arg-type]
        )
        await db.commit()
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == CampaignContactStatus.FAILED.value
    assert contact.last_call_outcome == "terminal_status_missing"
    campaign = await _campaign(factory, campaign_id)
    assert (campaign.contacts_failed, campaign.contacts_completed) == (1, 0)


async def test_a_telnyx_campaign_dial_carries_a_call_ref_and_a_status_callback(
    factory: async_sessionmaker[AsyncSession], hooks: dict[str, Any]
) -> None:
    """The record is NULL-id until the first verified webhook, which here is a
    status callback (no answer), found and bound through the dialled call_ref."""
    campaign_id = await _seed(factory, contacts=1)
    service = FakeTelephony(call_id="")
    await _pass(factory, campaign_id, as_telnyx(service))
    status_url = service.last["status_callback_url"]
    assert "/webhooks/telnyx/status?call_ref=" in status_url
    assert (await _records(factory))[0].provider_call_id is None
    query = urlsplit(status_url).query
    done = await _post(
        "telnyx",
        hooks,
        "/webhooks/telnyx/status",
        query,
        {"CallSid": "v3:carrier-call-9", "CallStatus": "completed", "CallDuration": "5"},
    )
    assert done.status_code == 200, done.text
    (record,) = await _records(factory)
    assert record.provider_call_id == "v3:carrier-call-9"
    assert record.ended_at is not None


# --- configuration errors are not transient dial failures -------------------

CONFIG_MESSAGE = "No Telnyx account id for outbound calls: set 'Telnyx Account SID' in Settings."


async def test_a_telnyx_configuration_error_pauses_the_campaign_without_spending_attempts(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=3)
    fake = FakeTelephony(error=TelnyxConfigError(CONFIG_MESSAGE))

    with structlog.testing.capture_logs() as logs:
        await _pass(factory, campaign_id, fake)

    assert fake.dials == 1, "the same misconfiguration must not be tried once per contact"
    contacts = await _contacts(factory, campaign_id)
    assert [c.attempts for c in contacts] == [0, 0, 0], "no attempt may be burned"
    assert {c.status for c in contacts} == {PENDING}
    assert contacts[0].last_call_outcome == "configuration_error"
    campaign = await _campaign(factory, campaign_id)
    assert campaign.status == "paused", "retrying every tick cannot fix a missing id"
    assert campaign.last_error is not None
    assert CONFIG_MESSAGE in campaign.last_error
    assert campaign.error_count == 1
    assert campaign.last_error_at is not None
    assert campaign.contacts_failed == 0
    assert await _records(factory) == [], "no call was placed, so no call record is left"
    assert any(e["log_level"] == "error" and "configuration" in e["event"].lower() for e in logs)


async def test_a_campaign_with_no_telephony_credentials_is_paused_with_the_reason(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    campaign_id = await _seed(factory, contacts=2)

    with structlog.testing.capture_logs() as logs:
        await _pass(factory, campaign_id, None)  # type: ignore[arg-type]

    campaign = await _campaign(factory, campaign_id)
    assert campaign.status == "paused"
    assert campaign.last_error is not None
    assert "credentials" in campaign.last_error.lower()
    assert campaign.error_count == 1
    assert [c.attempts for c in await _contacts(factory, campaign_id)] == [0, 0]
    assert any(e["log_level"] == "error" for e in logs)


async def test_an_ordinary_dial_failure_is_still_retried(
    factory: async_sessionmaker[AsyncSession],
) -> None:
    """Only configuration errors are exempt: a carrier 5xx is transient."""
    campaign_id = await _seed(factory, contacts=1)
    await _pass(factory, campaign_id, FakeTelephony(error=_rest_error(500)))
    (contact,) = await _contacts(factory, campaign_id)
    assert contact.status == PENDING
    assert contact.attempts == 1
    assert (await _campaign(factory, campaign_id)).status == "running"
