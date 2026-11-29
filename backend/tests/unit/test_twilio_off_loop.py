"""The Twilio SDK is synchronous: a call must not freeze the event loop.

One blocked round trip stalls every audio stream on the worker, so each SDK call
runs in a worker thread, with an explicit timeout. A timeout that may have come
after Twilio received the request is ambiguous and must say so (never "sent",
never "definitely failed").
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import pytest
import requests
from twilio.http import HttpClient
from twilio.http.response import Response
from twilio.rest import Client

from app.core.config import settings
from app.services.telephony.twilio_service import TwilioService, TwilioTimeoutError

_CALL_BODY = json.dumps({"sid": "CA00000000000000000000000000000000"})
_NUMBER_BODY = json.dumps(
    {
        "sid": "PN00000000000000000000000000000000",
        "phone_number": "+447700900001",
        "friendly_name": "test",
        "capabilities": {"voice": True},
    }
)


class SlowHttpClient(HttpClient):
    """Sleeps in synchronous code, like a slow round trip does."""

    def __init__(self, delay: float, body: str = _CALL_BODY, error: Exception | None = None):
        super().__init__(logging.getLogger("test.twilio"), False, None)
        self.delay = delay
        self.body = body
        self.error = error
        self.requests: list[tuple[str, str]] = []

    def request(self, method: str, url: str, *args: Any, **kwargs: Any) -> Response:
        self.requests.append((method, url))
        time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return Response(200 if method == "GET" else 201, self.body)


def _service(http_client: HttpClient) -> TwilioService:
    service = TwilioService("AC00000000000000000000000000000000", "token")
    service.client = Client("AC00000000000000000000000000000000", "token", http_client=http_client)
    return service


async def _max_gap_while(coro: Any) -> tuple[Any, float]:
    """Run ``coro`` while a ticker records the longest stall of the loop."""
    gaps: list[float] = []
    stop = asyncio.Event()

    async def ticker() -> None:
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.01)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    try:
        result = await coro
    finally:
        stop.set()
        await task
    return result, max(gaps)


async def test_initiate_call_does_not_block_the_event_loop() -> None:
    service = _service(SlowHttpClient(0.4))
    info, worst_gap = await _max_gap_while(
        service.initiate_call("+447700900001", "+447700900002", "https://example.test/answer")
    )
    assert info.call_id.startswith("CA")
    assert worst_gap < 0.2, f"event loop stalled for {worst_gap:.2f}s during a Twilio call"


async def test_list_phone_numbers_does_not_block_the_event_loop() -> None:
    body = json.dumps(
        {
            "incoming_phone_numbers": [],
            "meta": {"key": "incoming_phone_numbers", "next_page_url": None},
        }
    )
    service = _service(SlowHttpClient(0.4, body=body))
    numbers, worst_gap = await _max_gap_while(service.list_phone_numbers())
    assert numbers == []
    assert worst_gap < 0.2, f"event loop stalled for {worst_gap:.2f}s during a Twilio call"


async def test_get_call_info_does_not_block_the_event_loop() -> None:
    service = _service(SlowHttpClient(0.4, error=requests.exceptions.ConnectionError("down")))
    info, worst_gap = await _max_gap_while(service.get_call_info("CA0"))
    assert info is None
    assert worst_gap < 0.2


def test_client_gets_an_explicit_timeout() -> None:
    service = TwilioService("AC00000000000000000000000000000000", "token")
    assert service.client.http_client.timeout == settings.TWILIO_TIMEOUT


async def test_read_timeout_on_call_create_is_ambiguous() -> None:
    service = _service(SlowHttpClient(0, error=requests.exceptions.ReadTimeout("slow")))
    with pytest.raises(TwilioTimeoutError) as caught:
        await service.initiate_call("+447700900001", "+447700900002", "https://example.test/answer")
    assert caught.value.ambiguous is True
    text = str(caught.value).lower()
    assert "may have been sent" in text
    assert "check" in text
    assert "failed" not in text


async def test_connect_timeout_is_a_definite_failure() -> None:
    service = _service(SlowHttpClient(0, error=requests.exceptions.ConnectTimeout("no route")))
    with pytest.raises(TwilioTimeoutError) as caught:
        await service.initiate_call("+447700900001", "+447700900002", "https://example.test/answer")
    assert caught.value.ambiguous is False
    assert "not" in str(caught.value).lower()


async def test_read_timeout_on_purchase_is_ambiguous() -> None:
    service = _service(SlowHttpClient(0, error=requests.exceptions.ReadTimeout("slow")))
    with pytest.raises(TwilioTimeoutError) as caught:
        await service.purchase_phone_number("+447700900001")
    assert caught.value.ambiguous is True


@pytest.mark.parametrize("method", ["hangup_call", "release_phone_number"])
async def test_timeout_on_a_boolean_call_is_not_reported_as_false(method: str) -> None:
    """``False`` means "did not happen"; a read timeout does not know that."""
    service = _service(SlowHttpClient(0, error=requests.exceptions.ReadTimeout("slow")))
    with pytest.raises(TwilioTimeoutError):
        await getattr(service, method)("XX0")


async def test_other_errors_on_a_boolean_call_still_return_false() -> None:
    service = _service(SlowHttpClient(0, error=requests.exceptions.ConnectionError("refused")))
    assert await service.hangup_call("CA0") is False


def test_timeout_reaches_the_api_caller_as_a_504_that_says_what_it_knows() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api.telephony import twilio_timeout_handler

    app = FastAPI()
    app.add_exception_handler(TwilioTimeoutError, twilio_timeout_handler)

    @app.get("/ambiguous")
    async def ambiguous() -> None:
        raise TwilioTimeoutError("place the call", ambiguous=True)

    @app.get("/definite")
    async def definite() -> None:
        raise TwilioTimeoutError("place the call", ambiguous=False)

    client = TestClient(app)
    a = client.get("/ambiguous")
    assert a.status_code == 504
    assert a.json()["ambiguous"] is True
    assert "may have been sent" in a.json()["detail"]
    d = client.get("/definite")
    assert d.status_code == 504
    assert d.json()["ambiguous"] is False
    assert "not sent" in d.json()["detail"]
