"""Request shapes the Telnyx service sends, checked against the documented schemas.

No network: an httpx MockTransport records each request and answers from a
table. Sources for the shapes:

* outbound dial: POST /texml/Accounts/{account_sid}/Calls, required To, From,
  ApplicationSid; optional Url, UrlMethod, StatusCallback, StatusCallbackMethod.
  The response (InitiateCallResult) holds only from, to, status.
  https://developers.telnyx.com/api-reference/texml-rest-commands/initiate-an-outbound-call
* update a phone number: tags, external_pin, hd_voice_enabled,
  customer_reference, address_id, connection_id, billing_group_id.
  https://developers.telnyx.com/api-reference/phone-number-configurations/update-a-phone-number
* TeXML application: status_callback, status_callback_method, voice_method in
  lowercase get|post (telnyx 4.178.0 texml_application_create_params).
"""

import json
from collections.abc import Callable

import httpx
import pytest

from app.core.config import settings
from app.services.telephony.base import CallStatus
from app.services.telephony.telnyx_service import TelnyxConfigError, TelnyxService

ACCOUNT = "f5586561-8ff0-4291-a51b-c7dfe4139ff9"
APP = "1293384261075731499"

Handler = Callable[[httpx.Request], httpx.Response]


def make_service(
    handler: Handler, *, account: str | None = ACCOUNT, app: str | None = APP
) -> tuple[TelnyxService, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    service = TelnyxService("KEY", account_sid=account, texml_application_id=app)
    service._http_client = httpx.AsyncClient(
        base_url="https://api.telnyx.com/v2", transport=httpx.MockTransport(record)
    )
    return service, seen


def body(request: httpx.Request) -> dict[str, object]:
    return json.loads(request.content)  # type: ignore[no-any-return]


DIAL_OK = httpx.Response(
    200, json={"from": "+447700900001", "to": "+447700900002", "status": "queued"}
)


async def test_dial_uses_documented_endpoint_and_body() -> None:
    service, seen = make_service(lambda _r: DIAL_OK)
    info = await service.initiate_call(
        "+447700900002",
        "+447700900001",
        "https://x.example/webhooks/telnyx/answer?agent_id=a&call_ref=t",
        agent_id="a",
        status_callback_url="https://x.example/webhooks/telnyx/status?call_ref=t",
    )
    assert len(seen) == 1
    req = seen[0]
    assert req.method == "POST"
    assert req.url.path == f"/v2/texml/Accounts/{ACCOUNT}/Calls"
    assert body(req) == {
        "To": "+447700900002",
        "From": "+447700900001",
        "ApplicationSid": APP,
        "Url": "https://x.example/webhooks/telnyx/answer?agent_id=a&call_ref=t",
        "UrlMethod": "POST",
        "StatusCallback": "https://x.example/webhooks/telnyx/status?call_ref=t",
        "StatusCallbackMethod": "POST",
    }
    # Telnyx returns no call id, so none is reported.
    assert info.call_id == ""
    assert info.call_control_id is None
    assert info.status is CallStatus.INITIATED


async def test_dial_required_fields_and_path_only() -> None:
    service, seen = make_service(lambda _r: DIAL_OK)
    await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")
    dial = seen[-1]
    assert (dial.method, dial.url.path) == ("POST", f"/v2/texml/Accounts/{ACCOUNT}/Calls")
    sent = body(dial)
    assert {"To", "From", "ApplicationSid"} <= set(sent)
    assert sent["Url"] == "https://x.example/a"
    assert not {"to", "from", "connection_id", "texml_url"} & set(sent)


async def test_dial_never_reports_an_id_the_response_does_not_carry() -> None:
    # Even if a stray field appears it is not the documented call id.
    service, _ = make_service(lambda _r: DIAL_OK)
    info = await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")
    assert info.call_id == ""


async def test_dial_omits_status_callback_when_not_given() -> None:
    service, seen = make_service(lambda _r: DIAL_OK)
    await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")
    sent = body(seen[0])
    assert "StatusCallback" not in sent
    assert "StatusCallbackMethod" not in sent


@pytest.mark.parametrize(
    ("account", "app", "missing"),
    [(None, APP, "TELNYX_ACCOUNT_SID"), (ACCOUNT, None, "TELNYX_TEXML_APPLICATION_ID")],
)
async def test_dial_without_account_or_application_fails_clearly(
    account: str | None, app: str | None, missing: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "TELNYX_ACCOUNT_SID", None, raising=False)
    monkeypatch.setattr(settings, "TELNYX_TEXML_APPLICATION_ID", None, raising=False)
    service, seen = make_service(lambda _r: DIAL_OK, account=account, app=app)
    with pytest.raises(TelnyxConfigError, match=missing):
        await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")
    assert seen == []


async def test_dial_falls_back_to_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "TELNYX_ACCOUNT_SID", ACCOUNT, raising=False)
    monkeypatch.setattr(settings, "TELNYX_TEXML_APPLICATION_ID", APP, raising=False)
    service, seen = make_service(lambda _r: DIAL_OK, account=None, app=None)
    await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")
    assert seen[0].url.path == f"/v2/texml/Accounts/{ACCOUNT}/Calls"
    assert body(seen[0])["ApplicationSid"] == APP


async def test_dial_http_error_propagates() -> None:
    service, _ = make_service(lambda _r: httpx.Response(404, json={"errors": []}))
    with pytest.raises(httpx.HTTPStatusError):
        await service.initiate_call("+447700900002", "+447700900001", "https://x.example/a")


async def test_configure_number_sends_only_documented_fields() -> None:
    service, seen = make_service(lambda _r: httpx.Response(200, json={"data": {}}))
    assert await service.configure_phone_number("PN1", texml_application_id=APP) is True
    req = seen[0]
    assert req.method == "PATCH"
    assert req.url.path == "/v2/phone_numbers/PN1"
    assert body(req) == {"connection_id": APP}


async def test_configure_number_returns_false_on_error_and_sends_nothing_empty() -> None:
    service, seen = make_service(lambda _r: httpx.Response(422, json={"errors": []}))
    assert await service.configure_phone_number("PN1", connection_id=APP) is False
    service2, seen2 = make_service(lambda _r: httpx.Response(200, json={}))
    assert await service2.configure_phone_number("PN1") is False
    assert seen2 == []
    assert len(seen) == 1


async def test_webhook_config_reports_failure_when_assignment_fails() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/texml_applications" and request.method == "GET":
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/v2/texml_applications":
            return httpx.Response(200, json={"data": {"id": APP}})
        return httpx.Response(422, json={"errors": []})  # the PATCH on the number

    service, _ = make_service(handler)
    assert await service.configure_phone_number_webhook("PN1", "https://x.example/v") is False


async def test_texml_application_create_payload_matches_schema() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": {"id": APP}})

    service, seen = make_service(handler)
    app_id = await service._get_or_create_texml_application(
        "https://x.example/v", "https://x.example/s"
    )
    assert app_id == APP
    create = next(r for r in seen if r.method == "POST")
    assert body(create) == {
        "friendly_name": "voice-noob-inbound",
        "voice_url": "https://x.example/v",
        "voice_method": "post",
        "status_callback": "https://x.example/s",
        "status_callback_method": "post",
    }


async def test_texml_application_update_payload_and_error_checked() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"data": [{"id": APP, "friendly_name": "voice-noob-inbound"}]}
            )
        return httpx.Response(422, json={"errors": []})

    service, seen = make_service(handler)
    # A rejected update must not be reported as a configured application.
    assert await service._get_or_create_texml_application("https://x/v", "https://x/s") is None
    patch = next(r for r in seen if r.method == "PATCH")
    assert body(patch) == {
        "friendly_name": "voice-noob-inbound",
        "voice_url": "https://x/v",
        "status_callback": "https://x/s",
    }


def _purchase_handler(order_status: str, number_listed: bool) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/v2/number_orders":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "order-1",
                        "status": order_status,
                        "phone_numbers": [
                            {
                                "id": "order-line-id",
                                "phone_number": "+447700900003",
                                "record_type": "number_order_phone_number",
                            }
                        ],
                    }
                },
            )
        if request.url.path == "/v2/phone_numbers":
            assert request.url.params["filter[phone_number]"] == "+447700900003"
            rows = [{"id": "resource-id", "phone_number": "+447700900003"}] if number_listed else []
            return httpx.Response(200, json={"data": rows})
        raise AssertionError(request.url)

    return handler


async def test_purchase_returns_phone_number_resource_id_not_order_line_id() -> None:
    service, _ = make_service(_purchase_handler("success", True))
    number = await service.purchase_phone_number("+447700900003")
    assert number.id == "resource-id"


async def test_purchase_pending_order_has_no_id_yet() -> None:
    service, _ = make_service(_purchase_handler("pending", False))
    number = await service.purchase_phone_number("+447700900003")
    assert number.id == ""
    assert number.phone_number == "+447700900003"


async def test_purchase_failed_order_raises() -> None:
    service, _ = make_service(_purchase_handler("failure", False))
    with pytest.raises(ValueError, match="failure"):
        await service.purchase_phone_number("+447700900003")
