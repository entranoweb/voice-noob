"""Every ElevenLabs request the rig makes backs off, and a give-up says which and how often.

429 waits the ``Retry-After``; 5xx and connection timeouts back off with jitter, bounded; any
other 4xx is final at once. When the bounds run out the error names the request and the number
of attempts, and a call whose connect failed that way is a rig failure ("void"), never a graded
pass. No network: ``httpx.MockTransport`` and a sleeper that only records.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from test_post_merge_review import FAST, bank, scenario  # noqa: F401, F811

from synthiq_caller.backoff import RetryPolicy
from synthiq_caller.clips import ClipBank
from synthiq_caller.director import Director
from synthiq_caller.grading import grade
from synthiq_caller.legs import elevenlabs_socket
from synthiq_caller.legs.elevenlabs_socket import ElevenLabsSocketLeg
from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader
from synthiq_caller.traces.lookup import ElevenLabsNumberTimeFinder, PhoneCall

Handler = Callable[[httpx.Request], httpx.Response | Exception]


class Sleeper:
    def __init__(self) -> None:
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)


def transport(handler: Handler, seen: list[httpx.Request]) -> httpx.MockTransport:
    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result = handler(request)
        if isinstance(result, Exception):
            raise result
        return result

    return httpx.MockTransport(respond)


def reader(handler: Handler, seen: list[httpx.Request], sleeper: Sleeper, attempts: int = 3):  # type: ignore[no-untyped-def]
    return ElevenLabsTraceReader(
        "k",
        transport=transport(handler, seen),
        policy=RetryPolicy(max_attempts=attempts),
        sleep=sleeper.sleep,
        jitter=lambda: 1.0,
    )


# ----- the recording (audio) --------------------------------------------------------------


async def test_the_audio_download_waits_the_retry_after_on_a_429_then_succeeds() -> None:
    seen: list[httpx.Request] = []
    sleeper = Sleeper()

    def handler(request: httpx.Request) -> httpx.Response:
        if len(seen) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, content=b"RIFFaudio")

    assert await reader(handler, seen, sleeper).fetch_audio("c1") == b"RIFFaudio"
    assert len(seen) == 2
    assert sleeper.slept == [7.0]


async def test_the_audio_download_gives_up_on_5xx_naming_the_request_and_attempts() -> None:
    seen: list[httpx.Request] = []
    sleeper = Sleeper()
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await reader(lambda r: httpx.Response(500), seen, sleeper).fetch_audio("c1")
    assert len(seen) == 3
    assert len(sleeper.slept) == 2
    text = str(caught.value)
    assert "recording of conversation c1" in text and "3 attempts" in text and "500" in text
    assert caught.value.response.status_code == 500


async def test_the_audio_download_does_not_retry_a_400() -> None:
    seen: list[httpx.Request] = []
    sleeper = Sleeper()
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await reader(lambda r: httpx.Response(400), seen, sleeper).fetch_audio("c1")
    assert len(seen) == 1 and sleeper.slept == []
    assert "1 attempt" in str(caught.value) and "3 attempts" not in str(caught.value)


# ----- the conversation and the lookup ----------------------------------------------------


async def test_a_conversation_read_that_times_out_every_time_says_how_often_it_tried() -> None:
    seen: list[httpx.Request] = []
    sleeper = Sleeper()
    with pytest.raises(httpx.TransportError) as caught:
        await reader(lambda r: httpx.ConnectTimeout("slow"), seen, sleeper).read("c1")
    assert len(seen) == 3 and len(sleeper.slept) == 2
    assert "conversation c1" in str(caught.value) and "3 attempts" in str(caught.value)


async def test_a_conversation_read_that_gives_up_names_the_request() -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await reader(lambda r: httpx.Response(503), seen, Sleeper()).read("c1")
    assert "conversation c1" in str(caught.value) and "3 attempts" in str(caught.value)
    assert caught.value.response.status_code == 503


async def test_the_lookup_gives_up_naming_the_request_and_attempts() -> None:
    seen: list[httpx.Request] = []
    finder = ElevenLabsNumberTimeFinder(
        "k",
        client=httpx.AsyncClient(transport=transport(lambda r: httpx.Response(502), seen)),
        policy=RetryPolicy(max_attempts=3),
        sleep=Sleeper().sleep,
        jitter=lambda: 1.0,
    )
    call = PhoneCall(
        carrier_ref="CA1",
        to_number="+447700900111",
        from_number="+447700900222",
        dialled_at_unix=1_700_000_000.0,
    )
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await finder.find(call)
    assert len(seen) == 3
    assert "3 attempts" in str(caught.value) and "conversations" in str(caught.value)


# ----- opening the conversation (the signed address) -------------------------------------


class _Socket:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send(self, message: str) -> None:
        self.sent.append(message)


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The signed-address request goes to a handler, sleeping only records, no socket opens."""
    state: dict[str, Any] = {"seen": [], "handler": None, "slept": [], "socket": _Socket()}
    real = httpx.AsyncClient

    def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport(lambda r: state["handler"](r), state["seen"])
        return real(*args, **kwargs)

    async def sleep(seconds: float) -> None:
        state["slept"].append(seconds)

    async def connect(url: str, **kwargs: Any) -> _Socket:
        state["url"] = url
        return state["socket"]  # type: ignore[no-any-return]

    monkeypatch.setattr(elevenlabs_socket.httpx, "AsyncClient", client)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(elevenlabs_socket.websockets, "connect", connect)
    return state


async def test_a_429_on_the_signed_address_waits_the_retry_after_then_connects(
    wire: dict[str, Any],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if len(wire["seen"]) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"signed_url": "wss://example.invalid/s"})

    wire["handler"] = handler
    await ElevenLabsSocketLeg("k", "agent").connect()
    assert len(wire["seen"]) == 2
    assert wire["slept"] == [3.0]
    assert wire["url"] == "wss://example.invalid/s"
    assert wire["socket"].sent  # the conversation was opened


async def test_5xx_on_the_signed_address_gives_up_with_a_clear_error_and_no_socket(
    wire: dict[str, Any],
) -> None:
    wire["handler"] = lambda r: httpx.Response(500)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await ElevenLabsSocketLeg("k", "agent").connect()
    attempts = len(wire["seen"])
    assert attempts == RetryPolicy().max_attempts
    assert "url" not in wire and not wire["socket"].sent
    text = str(caught.value)
    assert "signed address" in text and f"{attempts} attempts" in text and "500" in text


async def test_a_400_on_the_signed_address_is_not_retried(wire: dict[str, Any]) -> None:
    wire["handler"] = lambda r: httpx.Response(400)
    with pytest.raises(httpx.HTTPStatusError) as caught:
        await ElevenLabsSocketLeg("k", "agent").connect()
    assert len(wire["seen"]) == 1 and wire["slept"] == []
    assert "1 attempt" in str(caught.value)


async def test_a_timeout_on_the_signed_address_is_retried_then_reported(
    wire: dict[str, Any],
) -> None:
    wire["handler"] = lambda r: httpx.ReadTimeout("slow")
    with pytest.raises(httpx.TransportError) as caught:
        await ElevenLabsSocketLeg("k", "agent").connect()
    assert len(wire["seen"]) == RetryPolicy().max_attempts
    assert "signed address" in str(caught.value) and "attempts" in str(caught.value)


async def test_a_call_whose_signed_address_never_came_is_void_not_graded(
    wire: dict[str, Any],
    bank: ClipBank,  # noqa: F811
) -> None:

    wire["handler"] = lambda r: httpx.Response(503)
    director = Director(scenario(), ElevenLabsSocketLeg("k", "agent"), bank, turn_settings=FAST)
    result = await director.run()
    assert result.ended.startswith("rig error: could not place the call"), result.ended
    graded = grade(scenario(), result, None)
    assert (graded.outcome, graded.fault) == ("void", "rig")
