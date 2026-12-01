"""Campaign dialling and number purchase when a Twilio request times out.

An ambiguous failure (the request may have reached Twilio) must never lead to a
second purchase. The campaign dialling half of this lives in
``test_campaign_dialer.py``, against a real database.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

from app.api import telephony as telephony_api
from app.services.telephony.twilio_service import TwilioTimeoutError

if TYPE_CHECKING:
    import pytest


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
