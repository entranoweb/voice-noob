"""A number whose webhook failed at purchase can be reconnected without buying it again."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

from app.api import telephony as telephony_api
from app.services.telephony.base import PhoneNumber as CarrierNumber

if TYPE_CHECKING:
    import pytest
    from httpx import AsyncClient

    from app.models.user import User

OWNED_ID = "num-owned-1"
WORKSPACE = str(uuid.uuid4())


def _service(*, configure: Any) -> MagicMock:
    service = MagicMock()
    service.list_phone_numbers = AsyncMock(
        return_value=[
            CarrierNumber(
                id=OWNED_ID,
                phone_number="+447700900123",
                friendly_name=None,
                provider="telnyx",
                capabilities={"voice": True},
            )
        ]
    )
    service.configure_phone_number_webhook = configure
    return service


def _patch(monkeypatch: pytest.MonkeyPatch, service: MagicMock | None) -> None:
    monkeypatch.setattr(telephony_api, "get_telnyx_service", AsyncMock(return_value=service))
    monkeypatch.setattr(telephony_api, "get_twilio_service", AsyncMock(return_value=service))
    monkeypatch.setattr(telephony_api.settings, "PUBLIC_URL", "https://example.test")


def _url(number_id: str = OWNED_ID, provider: str = "telnyx") -> str:
    return (
        f"/api/v1/telephony/phone-numbers/{number_id}/webhook"
        f"?provider={provider}&workspace_id={WORKSPACE}"
    )


async def test_retry_success_reports_configured(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    configure = AsyncMock(return_value=True)
    _patch(monkeypatch, _service(configure=configure))

    resp = await client.post(_url())

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["webhook_configured"] is True
    assert body["webhook_warning"] is None
    assert body["id"] == OWNED_ID
    configure.assert_awaited_once_with(
        phone_number_id=OWNED_ID, voice_url="https://example.test/webhooks/telnyx/voice"
    )


async def test_retry_is_idempotent(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    _patch(monkeypatch, _service(configure=AsyncMock(return_value=True)))

    first = await client.post(_url())
    second = await client.post(_url())

    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


async def test_retry_carrier_failure_reports_not_configured(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    _patch(monkeypatch, _service(configure=AsyncMock(return_value=False)))

    resp = await client.post(_url())

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["webhook_configured"] is False
    assert body["webhook_warning"]


async def test_retry_without_public_url_is_not_reported_as_configured(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    configure = AsyncMock(return_value=True)
    _patch(monkeypatch, _service(configure=configure))
    monkeypatch.setattr(telephony_api.settings, "PUBLIC_URL", "")

    resp = await client.post(_url())

    assert resp.status_code == 200, resp.text
    assert resp.json()["webhook_configured"] is False
    configure.assert_not_awaited()


async def test_retry_twilio_uses_the_same_path(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    configure = AsyncMock(return_value=True)
    _patch(monkeypatch, _service(configure=configure))

    resp = await client.post(_url(provider="twilio"))

    assert resp.status_code == 200, resp.text
    assert resp.json()["webhook_configured"] is True
    configure.assert_awaited_once_with(
        phone_number_id=OWNED_ID, voice_url="https://example.test/webhooks/twilio/voice"
    )


async def test_other_workspaces_number_is_404_and_untouched(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    configure = AsyncMock(return_value=True)
    _patch(monkeypatch, _service(configure=configure))

    resp = await client.post(_url(number_id="num-from-another-workspace"))

    assert resp.status_code == 404
    assert resp.json()["detail"] == "Phone number not found"
    configure.assert_not_awaited()


async def test_missing_credentials_is_400(
    authenticated_test_client: tuple[AsyncClient, User], monkeypatch: pytest.MonkeyPatch
) -> None:
    client, _ = authenticated_test_client
    _patch(monkeypatch, None)

    resp = await client.post(_url())

    assert resp.status_code == 400


async def test_unauthenticated_is_401(test_client: AsyncClient) -> None:
    resp = await test_client.post(_url())
    assert resp.status_code == 401
