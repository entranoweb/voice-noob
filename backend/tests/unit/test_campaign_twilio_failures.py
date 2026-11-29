"""Campaign dialling and number purchase when a Twilio request times out.

An ambiguous failure (the request may have reached Twilio) must never lead to a
second dial or a second purchase.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import requests
from twilio.base.exceptions import TwilioRestException

from app.api import telephony as telephony_api
from app.models.campaign import CampaignContactStatus
from app.services.campaign_worker import CampaignWorker
from app.services.telephony.twilio_service import TwilioTimeoutError


class FakeTelephony:
    def __init__(self, error: Exception) -> None:
        self.error = error
        self.create_calls = 0

    async def initiate_call(self, **_: Any) -> Any:
        self.create_calls += 1
        raise self.error


def _tick(error: Exception, *, attempts_before: int = 0, max_attempts: int = 3):
    campaign = SimpleNamespace(
        id=uuid.uuid4(),
        name="c",
        agent_id=uuid.uuid4(),
        scheduled_end=None,
        calling_hours_start=None,
        calling_hours_end=None,
        calling_days=None,
        max_concurrent_calls=5,
        calls_per_minute=60,
        max_attempts_per_contact=max_attempts,
        retry_delay_minutes=7,
        from_phone_number="+447700900002",
        contacts_failed=0,
        contacts_called=0,
    )
    cc = SimpleNamespace(
        id=uuid.uuid4(),
        contact_id=1,
        contact=SimpleNamespace(id=1, phone_number="+447700900001"),
        status=CampaignContactStatus.PENDING.value,
        attempts=attempts_before,
        last_call_outcome=None,
        next_attempt_at=None,
    )
    active = MagicMock()
    active.scalar.return_value = 0
    pending = MagicMock()
    pending.scalars.return_value.all.return_value = [cc]
    db = MagicMock()
    db.execute = AsyncMock(side_effect=[active, pending])
    db.commit = AsyncMock()
    service = FakeTelephony(error)
    worker = CampaignWorker("https://example.test")
    worker._get_telephony_service = AsyncMock(return_value=service)  # type: ignore[method-assign]
    return worker, campaign, cc, db, service


def _rest_error(status: int) -> TwilioRestException:
    return TwilioRestException(status, "https://api.twilio.test/x", "boom")


AMBIGUOUS = [
    pytest.param(TwilioTimeoutError("place the call", ambiguous=True), id="read-timeout"),
    pytest.param(_rest_error(502), id="502"),
    pytest.param(_rest_error(503), id="503"),
    pytest.param(_rest_error(504), id="504"),
    pytest.param(requests.exceptions.ConnectionError("reset"), id="connection-error"),
    pytest.param(requests.exceptions.ChunkedEncodingError("cut"), id="chunked"),
]


@pytest.mark.parametrize("error", AMBIGUOUS)
async def test_ambiguous_failure_is_not_redialled(error: Exception) -> None:
    worker, campaign, cc, db, service = _tick(error)
    await worker._process_campaign(campaign, db)
    assert service.create_calls == 1
    assert cc.status == CampaignContactStatus.FAILED.value
    assert cc.last_call_outcome == "initiation_unconfirmed"
    assert cc.next_attempt_at is None
    assert campaign.contacts_failed == 1


async def test_connect_timeout_is_retried_as_before() -> None:
    error = TwilioTimeoutError("place the call", ambiguous=False)
    worker, campaign, cc, db, service = _tick(error)
    await worker._process_campaign(campaign, db)
    assert service.create_calls == 1
    assert cc.status == CampaignContactStatus.PENDING.value
    assert cc.last_call_outcome == "initiation_failed"
    assert cc.next_attempt_at is not None
    assert campaign.contacts_failed == 0


async def test_definite_rest_error_is_retried() -> None:
    worker, campaign, cc, db, _ = _tick(_rest_error(400))
    await worker._process_campaign(campaign, db)
    assert cc.status == CampaignContactStatus.PENDING.value
    assert cc.last_call_outcome == "initiation_failed"


async def test_webhook_timeout_after_purchase_does_not_fail_the_purchase(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(telephony_api.settings, "PUBLIC_URL", "https://example.test")
    service = MagicMock()
    service.configure_phone_number_webhook = AsyncMock(
        side_effect=TwilioTimeoutError("configure the phone number webhook", ambiguous=False)
    )
    ok = await telephony_api._configure_webhook_for_provider(service, "PN0", "twilio", MagicMock())
    assert ok is False


async def test_webhook_configured_is_true_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(telephony_api.settings, "PUBLIC_URL", "https://example.test")
    service = MagicMock()
    service.configure_phone_number_webhook = AsyncMock(return_value=True)
    assert await telephony_api._configure_webhook_for_provider(
        service, "PN0", "twilio", MagicMock()
    )


def test_purchase_response_can_say_the_webhook_is_not_configured() -> None:
    body = telephony_api.PhoneNumberResponse(
        id="PN0",
        phone_number="+447700900001",
        provider="twilio",
        webhook_configured=False,
        webhook_warning="Number purchased; webhook not configured.",
    )
    assert body.webhook_configured is False
    assert "purchased" in (body.webhook_warning or "")
