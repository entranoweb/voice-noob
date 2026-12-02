"""Per-workspace Telnyx account and TeXML application ids.

A workspace that brings its own Telnyx account has its own account UUID and its
own TeXML application. The global settings are the fallback, and a dial with
neither set must say so, naming where to set it.

No network: an httpx MockTransport records the dial.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.api import telephony as telephony_api
from app.core.config import settings
from app.services import campaign_worker
from app.services.telephony.telnyx_service import TelnyxConfigError, TelnyxService

WS_ACCOUNT = "11111111-1111-1111-1111-111111111111"
WS_APP = "2222222222222222222"
GLOBAL_ACCOUNT = "99999999-9999-9999-9999-999999999999"
GLOBAL_APP = "8888888888888888888"


def _row(**overrides: Any) -> SimpleNamespace:
    base = {
        "telnyx_api_key": "KEY",
        "telnyx_public_key": None,
        "telnyx_account_sid": None,
        "telnyx_texml_application_id": None,
    }
    return SimpleNamespace(**{**base, **overrides})


def _recording(service: TelnyxService) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "queued"})

    service._http_client = httpx.AsyncClient(
        base_url="https://api.telnyx.com/v2", transport=httpx.MockTransport(handler)
    )
    return seen


async def _dial(service: TelnyxService) -> None:
    await service.initiate_call("+447700900002", "+447700900001", "https://x.example/answer")


async def _service_for(monkeypatch: pytest.MonkeyPatch, row: SimpleNamespace) -> TelnyxService:
    """The service the dial endpoint builds for a workspace whose settings are ``row``."""

    async def _keys(*_a: Any, **_k: Any) -> SimpleNamespace:
        return row

    monkeypatch.setattr(telephony_api, "get_user_api_keys", _keys)
    service = await telephony_api.get_telnyx_service(1, None, workspace_id=uuid.uuid4())  # type: ignore[arg-type]
    assert service is not None
    return service


@pytest.fixture
def global_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TELNYX_ACCOUNT_SID", GLOBAL_ACCOUNT)
    monkeypatch.setattr(settings, "TELNYX_TEXML_APPLICATION_ID", GLOBAL_APP)


@pytest.fixture
def no_global_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TELNYX_ACCOUNT_SID", None)
    monkeypatch.setattr(settings, "TELNYX_TEXML_APPLICATION_ID", None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("global_ids")
async def test_workspace_ids_are_used_for_the_dial_not_the_global_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _keys(*_a: Any, **_k: Any) -> SimpleNamespace:
        return _row(telnyx_account_sid=WS_ACCOUNT, telnyx_texml_application_id=WS_APP)

    monkeypatch.setattr(telephony_api, "get_user_api_keys", _keys)
    service = await telephony_api.get_telnyx_service(1, None, workspace_id=uuid.uuid4())  # type: ignore[arg-type]
    assert service is not None
    seen = _recording(service)

    await _dial(service)

    assert seen[0].url.path == f"/v2/texml/Accounts/{WS_ACCOUNT}/Calls"
    assert json.loads(seen[0].content)["ApplicationSid"] == WS_APP


@pytest.mark.asyncio
@pytest.mark.usefixtures("global_ids")
async def test_a_workspace_with_no_ids_falls_back_to_the_global_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _keys(*_a: Any, **_k: Any) -> SimpleNamespace:
        return _row()

    monkeypatch.setattr(telephony_api, "get_user_api_keys", _keys)
    service = await telephony_api.get_telnyx_service(1, None, workspace_id=uuid.uuid4())  # type: ignore[arg-type]
    assert service is not None
    seen = _recording(service)

    await _dial(service)

    assert seen[0].url.path == f"/v2/texml/Accounts/{GLOBAL_ACCOUNT}/Calls"
    assert json.loads(seen[0].content)["ApplicationSid"] == GLOBAL_APP


@pytest.mark.asyncio
@pytest.mark.usefixtures("global_ids")
async def test_each_id_falls_back_on_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    service = await _service_for(monkeypatch, _row(telnyx_account_sid=WS_ACCOUNT))
    seen = _recording(service)
    await _dial(service)
    assert seen[0].url.path == f"/v2/texml/Accounts/{WS_ACCOUNT}/Calls"
    assert json.loads(seen[0].content)["ApplicationSid"] == GLOBAL_APP


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_global_ids")
@pytest.mark.parametrize(
    ("row", "missing"),
    [
        (_row(), "account"),
        (_row(telnyx_account_sid=WS_ACCOUNT), "application"),
        (_row(telnyx_texml_application_id=WS_APP), "account"),
    ],
)
async def test_no_id_anywhere_is_a_clear_error_naming_both_places_to_set_it(
    monkeypatch: pytest.MonkeyPatch, row: SimpleNamespace, missing: str
) -> None:
    service = await _service_for(monkeypatch, row)
    seen = _recording(service)

    with pytest.raises(TelnyxConfigError) as err:
        await _dial(service)

    message = str(err.value)
    assert seen == [], "nothing may be sent to the carrier with an id missing"
    assert "workspace" in message.lower()
    if missing == "account":
        assert "TELNYX_ACCOUNT_SID" in message
        assert "Account SID" in message
    else:
        assert "TELNYX_TEXML_APPLICATION_ID" in message
        assert "Application ID" in message


@pytest.mark.asyncio
@pytest.mark.usefixtures("global_ids")
async def test_the_campaign_worker_dials_with_the_workspace_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _keys(*_a: Any, **_k: Any) -> SimpleNamespace:
        return _row(telnyx_account_sid=WS_ACCOUNT, telnyx_texml_application_id=WS_APP)

    monkeypatch.setattr(campaign_worker, "get_user_api_keys", _keys)
    campaign = SimpleNamespace(user_id=uuid.uuid4(), workspace_id=uuid.uuid4())
    worker = campaign_worker.CampaignWorker.__new__(campaign_worker.CampaignWorker)
    service = await worker._get_telephony_service(
        campaign,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
    )
    assert isinstance(service, TelnyxService)
    seen = _recording(service)

    await _dial(service)

    assert seen[0].url.path == f"/v2/texml/Accounts/{WS_ACCOUNT}/Calls"
