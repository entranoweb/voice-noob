"""Provider rate limits and outages: honour Retry-After, back off, never duplicate a call.

Twilio: https://www.twilio.com/docs/voice/api/call-resource (create, list filters, update
``Status=completed``) and https://www.twilio.com/docs/api/errors/20429 (429: back off and retry).
ElevenLabs: https://elevenlabs.io/docs/api-reference/introduction (429 / 5xx errors).
No network: httpx.MockTransport, and an injected sleep and clock.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from synthiq_caller.backoff import RetryPolicy, retry_after_s
from synthiq_caller.batch import read_trace_when_ready
from synthiq_caller.legs.twilio_media import PhoneConfig, TwilioMediaLeg
from synthiq_caller.line_guard import LineBusy, LineGuard
from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader
from synthiq_caller.traces.lookup import (
    ElevenLabsNumberTimeFinder,
    LookupTraceReader,
    PhoneCall,
)
from synthiq_caller.twilio_rest import CallCreateUncertain, Credentials, ProviderRefused, TwilioRest

TO, FROM = "+447700900111", "+447700900222"
CALL_KW = {
    "to": TO,
    "from_": FROM,
    "twiml": "<Response/>",
    "status_callback": "https://h/status/x",
    "record": False,
    "timeout_s": 30,
    "time_limit_s": 600,
}


class Sleeper:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    def clock(self) -> float:
        return self.now


def rest_with(
    handler: Callable[[httpx.Request], httpx.Response | Exception],
    sleeper: Sleeper,
    **policy: float,
) -> TwilioRest:
    def respond(request: httpx.Request) -> httpx.Response:
        result = handler(request)
        if isinstance(result, Exception):
            raise result
        return result

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return TwilioRest(
        Credentials("AC1", "t"),
        client=client,
        policy=RetryPolicy(**policy) if policy else RetryPolicy(),
        sleep=sleeper.sleep,
        clock=sleeper.clock,
        jitter=lambda: 1.0,
    )


def calls_listing(
    calls: list[dict[str, str | None]], *, page_size: int = 50, seen: list[httpx.URL] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    """Twilio's Calls list: the Status, From and To filters applied server side, and paged.

    https://www.twilio.com/docs/voice/api/call-resource#read-multiple-call-resources
    A call that is still queued has no start time yet (``start_time`` null).
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request.url)
        params = request.url.params
        matching = [
            c
            for c in calls
            if c.get("status") == params.get("Status", c.get("status"))
            and params.get("From", FROM) == FROM
            and params.get("To", TO) == TO
            # A StartTime filter cannot match a call that has not started (still queued).
            and not (
                any(k.startswith("StartTime") for k in params)
                and "start_time" in c
                and c["start_time"] is None
            )
        ]
        page = int(params.get("Page", 0))
        chunk = matching[page * page_size : (page + 1) * page_size]
        more = (page + 1) * page_size < len(matching)
        next_uri = None
        if more:
            query = httpx.QueryParams({**dict(params), "Page": str(page + 1)})
            next_uri = f"{request.url.path}?{query}"
        return httpx.Response(200, json={"calls": chunk, "next_page_uri": next_uri})

    return handler


# ----- Retry-After ------------------------------------------------------------------------


def test_retry_after_reads_seconds_and_http_dates() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    assert retry_after_s({"Retry-After": "7"}, now=now) == 7.0
    later = format_datetime(now + timedelta(seconds=12), usegmt=True)
    assert retry_after_s({"Retry-After": later}, now=now) == 12.0
    past = format_datetime(now - timedelta(seconds=12), usegmt=True)
    assert retry_after_s({"Retry-After": past}, now=now) == 0.0
    assert retry_after_s({"Retry-After": "soon"}, now=now) is None
    assert retry_after_s({}, now=now) is None


# ----- Twilio create ----------------------------------------------------------------------


async def test_a_429_waits_the_retry_after_then_creates_once() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if len(posts) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"code": 20429})
        return httpx.Response(201, json={"sid": "CA1"})

    rest = rest_with(handler, sleeper)
    assert await rest.create_call(**CALL_KW) == "CA1"
    assert sleeper.slept == [7.0]
    assert len(posts) == 2


async def test_a_5xx_on_create_is_not_retried_but_looked_up_and_hung_up() -> None:
    sleeper, creates, ended = Sleeper(), [], []

    def handler(request: httpx.Request) -> httpx.Response:
        if _is_create(request):
            creates.append(request)
            return httpx.Response(503, text="unavailable")
        if request.method == "GET":
            return calls_listing([{"sid": "CAlive", "status": "queued", "start_time": None}])(
                request
            )
        ended.append(request.url.path)
        return httpx.Response(200, json={"status": "completed"})

    rest = rest_with(handler, sleeper)
    with pytest.raises(ProviderRefused, match="503") as refused:
        await rest.create_call(**CALL_KW)
    assert refused.value.status_code == 503
    assert len(creates) == 1
    assert [p.rsplit("/", 1)[-1] for p in ended] == ["CAlive.json"]


async def test_a_5xx_on_create_with_a_failed_lookup_still_stops_after_one_create() -> None:
    sleeper, creates = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        if _is_create(request):
            creates.append(request)
            return httpx.Response(500)
        return httpx.Response(401)

    with pytest.raises(ProviderRefused, match="500"):
        await rest_with(handler, sleeper).create_call(**CALL_KW)
    assert len(creates) == 1


async def test_a_5xx_on_create_leaves_the_line_unsafe(tmp_path: Path) -> None:
    sleeper, creates = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        if _is_create(request):
            creates.append(request)
            return httpx.Response(502)
        if request.method == "GET":
            return calls_listing([{"sid": "CAlive", "status": "ringing"}])(request)
        return httpx.Response(200, json={"status": "completed"})

    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    with pytest.raises(ProviderRefused):
        await _leg(rest_with(handler, sleeper), guard).connect()
    assert len(creates) == 1
    with pytest.raises(LineBusy):
        await guard.acquire(TO)


async def test_a_5xx_on_hang_up_is_retried_with_backoff() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if len(posts) < 3:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, json={"status": "completed"})

    await rest_with(handler, sleeper, base_s=1.0).end_call("CA9")
    assert len(posts) == 3
    assert 0 < sleeper.slept[0] < sleeper.slept[1]


async def test_a_400_is_refused_at_once_and_never_retried() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(400, json={"code": 21211, "message": "bad number"})

    rest = rest_with(handler, sleeper)
    with pytest.raises(ProviderRefused, match="400") as refused:
        await rest.create_call(**CALL_KW)
    assert refused.value.status_code == 400
    assert len(posts) == 1
    assert sleeper.slept == []


async def test_retries_are_bounded_by_attempts() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(500, text="boom")

    rest = rest_with(handler, sleeper, max_attempts=3)
    with pytest.raises(ProviderRefused, match="500"):
        await rest.end_call("CA9")
    assert len(posts) == 3


async def test_a_retry_after_longer_than_the_time_bound_gives_up_instead_of_waiting() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        return httpx.Response(429, headers={"Retry-After": "3600"})

    rest = rest_with(handler, sleeper, total_s=30.0)
    with pytest.raises(RuntimeError, match="429"):
        await rest.create_call(**CALL_KW)
    assert len(posts) == 1
    assert sleeper.slept == []


def _is_create(request: httpx.Request) -> bool:
    return request.method == "POST" and request.url.path.endswith("/Calls.json")


async def test_a_create_that_times_out_finds_the_call_hangs_it_up_and_never_creates_again() -> None:
    sleeper, creates, ended, listed = Sleeper(), [], [], []

    def handler(request: httpx.Request) -> httpx.Response | Exception:
        if _is_create(request):
            creates.append(request)
            return httpx.ReadTimeout("no answer", request=request)
        if request.method == "GET":
            listed.append(request.url)
            return calls_listing(
                [{"sid": "CAlive", "status": "ringing"}, {"sid": "CAold", "status": "completed"}]
            )(request)
        ended.append(request.url.path)
        return httpx.Response(200, json={"status": "completed"})

    rest = rest_with(handler, sleeper)
    with pytest.raises(CallCreateUncertain) as caught:
        await rest.create_call(**CALL_KW)
    assert len(creates) == 1
    assert [p.rsplit("/", 1)[-1] for p in ended] == ["CAlive.json"]
    assert caught.value.line_clear is True
    params = listed[0].params
    assert params["From"] == FROM and params["To"] == TO
    assert not any(k.startswith("StartTime") for k in params)
    assert {u.params["Status"] for u in listed} == {"queued", "ringing", "in-progress"}


async def test_a_create_whose_lookup_finds_nothing_leaves_the_line_unconfirmed() -> None:
    sleeper, creates = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response | Exception:
        if _is_create(request):
            creates.append(request)
            return httpx.ReadTimeout("no answer", request=request)
        return calls_listing([])(request)

    with pytest.raises(CallCreateUncertain) as caught:
        await rest_with(handler, sleeper).create_call(**CALL_KW)
    assert len(creates) == 1
    assert caught.value.line_clear is False


async def test_a_failed_lookup_is_an_unsafe_line_and_stops() -> None:
    sleeper, creates = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response | Exception:
        if _is_create(request):
            creates.append(request)
            return httpx.ReadError("dropped")
        return httpx.Response(401, json={"code": 20003})

    with pytest.raises(CallCreateUncertain) as caught:
        await rest_with(handler, sleeper).create_call(**CALL_KW)
    assert len(creates) == 1
    assert caught.value.line_clear is False
    assert "look" in str(caught.value)


async def test_a_connect_error_before_anything_was_sent_is_retried() -> None:
    sleeper, creates = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response | Exception:
        creates.append(request)
        if len(creates) == 1:
            return httpx.ConnectError("refused", request=request)
        return httpx.Response(201, json={"sid": "CA3"})

    assert await rest_with(handler, sleeper).create_call(**CALL_KW) == "CA3"
    assert len(creates) == 2


async def test_a_429_on_hang_up_is_retried_so_a_live_call_is_not_left() -> None:
    sleeper, posts = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if len(posts) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"status": "completed"})

    await rest_with(handler, sleeper).end_call("CA9")
    assert len(posts) == 2
    assert sleeper.slept == [2.0]


# ----- the line guard still holds ---------------------------------------------------------


def _leg(rest: TwilioRest, guard: LineGuard) -> TwilioMediaLeg:
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number=TO,
            from_number=FROM,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_to=(TO,),
            line_guard=guard,
        ),
        rest,  # type: ignore[arg-type]
        auth_token="t",  # noqa: S106 - a test value
    )
    return leg


def _timeout_rest(
    sleeper: Sleeper, *, lookup_ok: bool, live: list[dict[str, str | None]], creates: list[object]
) -> TwilioRest:
    def handler(request: httpx.Request) -> httpx.Response | Exception:
        if _is_create(request):
            creates.append(request)
            return httpx.ReadTimeout("no answer", request=request)
        if request.method == "GET":
            return calls_listing(live)(request) if lookup_ok else httpx.Response(500)
        return httpx.Response(200, json={"status": "completed"})

    return rest_with(handler, sleeper)


async def test_a_hung_up_orphan_frees_the_line_with_one_create(tmp_path: Path) -> None:
    sleeper, creates = Sleeper(), []
    rest = _timeout_rest(
        sleeper, lookup_ok=True, live=[{"sid": "CAlive", "status": "queued"}], creates=creates
    )
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = _leg(rest, guard)
    with pytest.raises(CallCreateUncertain):
        await leg.connect()
    assert len(creates) == 1
    (await guard.acquire(TO)).release()


async def test_an_unresolved_create_leaves_the_line_unsafe_with_one_create(tmp_path: Path) -> None:
    sleeper, creates = Sleeper(), []
    rest = _timeout_rest(sleeper, lookup_ok=False, live=[], creates=creates)
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = _leg(rest, guard)
    with pytest.raises(CallCreateUncertain):
        await leg.connect()
    assert len(creates) == 1
    with pytest.raises(LineBusy):
        await guard.acquire(TO)


# ----- ElevenLabs -------------------------------------------------------------------------

DONE = {"conversation_id": "c1", "status": "done", "transcript": []}


def reader_with(
    handler: Callable[[httpx.Request], httpx.Response], sleeper: Sleeper, **policy: float
) -> ElevenLabsTraceReader:
    return ElevenLabsTraceReader(
        "k",
        transport=httpx.MockTransport(handler),
        policy=RetryPolicy(**policy) if policy else RetryPolicy(),
        sleep=sleeper.sleep,
        jitter=lambda: 1.0,
    )


async def test_elevenlabs_429_honours_retry_after_then_reads() -> None:
    sleeper, gets = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        gets.append(request)
        if len(gets) == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        return httpx.Response(200, json=DONE)

    trace = await reader_with(handler, sleeper).read("c1")
    assert trace.final
    assert len(gets) == 2
    assert 4.0 in sleeper.slept


async def test_elevenlabs_5xx_gives_up_as_an_error_not_an_empty_trace() -> None:
    sleeper, gets = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        gets.append(request)
        return httpx.Response(503)

    with pytest.raises(httpx.HTTPStatusError):
        await reader_with(handler, sleeper, max_attempts=3).read("c1")
    assert len(gets) == 3


async def test_elevenlabs_401_is_not_retried() -> None:
    sleeper, gets = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        gets.append(request)
        return httpx.Response(401)

    with pytest.raises(httpx.HTTPStatusError):
        await reader_with(handler, sleeper).read("c1")
    assert len(gets) == 1


async def test_the_finder_retries_a_429_on_the_list_then_finds_the_call() -> None:
    sleeper, lists = Sleeper(), []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/conversations"):
            lists.append(request)
            if len(lists) == 1:
                return httpx.Response(429, headers={"Retry-After": "3"})
            return httpx.Response(
                200, json={"conversations": [{"conversation_id": "c1"}], "has_more": False}
            )
        phone = {"direction": "inbound", "agent_number": TO, "external_number": FROM}
        return httpx.Response(
            200, json={"conversation_id": "c1", "metadata": {"phone_call": phone}}
        )

    finder = ElevenLabsNumberTimeFinder(
        "k",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        policy=RetryPolicy(),
        sleep=sleeper.sleep,
        jitter=lambda: 1.0,
    )
    call = PhoneCall("CA1", TO, FROM, dialled_at_unix=1000.0, ended_at_unix=1010.0)
    assert await finder.find(call) == "c1"
    assert sleeper.slept == [3.0]


async def test_a_trace_the_platform_would_not_serve_is_not_graded() -> None:
    sleeper = Sleeper()
    reader = reader_with(lambda request: httpx.Response(429), sleeper, max_attempts=2)

    async def no_wait(_: float) -> None:
        return None

    class Record:
        call_ref = "c1"
        timeline: list[dict[str, str]] = [{"kind": "agent"}]

    trace, error = await read_trace_when_ready(
        reader,
        Record(),
        attempts=1,
        wait=no_wait,  # type: ignore[arg-type]
    )
    assert trace is None
    assert "429" in error


async def test_lookup_reader_surfaces_a_giveup_not_a_not_found() -> None:
    sleeper = Sleeper()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    finder = ElevenLabsNumberTimeFinder(
        "k",
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        policy=RetryPolicy(max_attempts=2),
        sleep=sleeper.sleep,
        jitter=lambda: 1.0,
    )
    call = PhoneCall("CA1", TO, FROM, dialled_at_unix=1000.0, ended_at_unix=1010.0)
    reader = LookupTraceReader(
        finder, reader_with(handler, sleeper), lambda _: call, wait=sleeper.sleep
    )
    with pytest.raises(httpx.HTTPStatusError):
        await reader.read("CA1")


# ----- the live-call lookup ---------------------------------------------------------------


def _timeout_create(calls_handler: Callable[[httpx.Request], httpx.Response], ended: list[str]):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response | Exception:
        if _is_create(request):
            return httpx.ReadTimeout("no answer", request=request)
        if request.method == "GET":
            return calls_handler(request)
        ended.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(200, json={"status": "completed"})

    return handler


async def test_a_queued_call_with_no_start_time_is_found_and_hung_up() -> None:
    ended: list[str] = []
    calls: list[dict[str, str | None]] = [
        {"sid": "CAqueued", "status": "queued", "start_time": None}
    ]
    rest = rest_with(_timeout_create(calls_listing(calls), ended), Sleeper())
    with pytest.raises(CallCreateUncertain) as caught:
        await rest.create_call(**CALL_KW)
    assert ended == ["CAqueued.json"]
    assert caught.value.line_clear is True


async def test_the_lookup_follows_pages_to_find_every_live_call() -> None:
    ended: list[str] = []
    calls: list[dict[str, str | None]] = [
        {"sid": f"CA{i}", "status": "in-progress"} for i in range(5)
    ]
    rest = rest_with(_timeout_create(calls_listing(calls, page_size=2), ended), Sleeper())
    with pytest.raises(CallCreateUncertain):
        await rest.create_call(**CALL_KW)
    assert sorted(ended) == [f"CA{i}.json" for i in range(5)]


async def test_a_lookup_with_more_pages_than_the_bound_is_a_failed_lookup() -> None:
    ended: list[str] = []
    calls: list[dict[str, str | None]] = [{"sid": f"CA{i}", "status": "ringing"} for i in range(40)]
    rest = rest_with(_timeout_create(calls_listing(calls, page_size=1), ended), Sleeper())
    with pytest.raises(CallCreateUncertain) as caught:
        await rest.create_call(**CALL_KW)
    assert caught.value.line_clear is False
    assert "look" in str(caught.value)


# ----- Retry-After edge cases ---------------------------------------------------------------


@pytest.mark.parametrize("value", ["\u00b2", "\u0663", "1e3", "-5", "5 seconds"])
def test_a_retry_after_that_is_not_plain_seconds_falls_back_to_backoff(value: str) -> None:
    assert retry_after_s({"Retry-After": value}, now=datetime(2026, 1, 1, tzinfo=UTC)) is None


async def test_an_http_date_retry_after_is_measured_from_the_injected_clock() -> None:
    sleeper, posts = Sleeper(), []
    now = datetime(2030, 1, 1, tzinfo=UTC)
    when = format_datetime(now + timedelta(seconds=9), usegmt=True)

    def handler(request: httpx.Request) -> httpx.Response:
        posts.append(request)
        if len(posts) == 1:
            return httpx.Response(429, headers={"Retry-After": when})
        return httpx.Response(201, json={"sid": "CA1"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest = TwilioRest(
        Credentials("AC1", "t"),
        client=client,
        sleep=sleeper.sleep,
        clock=sleeper.clock,
        jitter=lambda: 1.0,
        now=lambda: now,
    )
    await rest.create_call(**CALL_KW)
    assert sleeper.slept == [9.0]
