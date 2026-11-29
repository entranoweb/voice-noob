"""A phone call is looked for inside its own span, never inside the call before it."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from synthiq_caller.batch import read_trace_when_ready, reread_missing_traces
from synthiq_caller.director import RunRecord
from synthiq_caller.jsonio import write_run
from synthiq_caller.traces.base import Trace
from synthiq_caller.traces.lookup import (
    ElevenLabsNumberTimeFinder,
    LookupTraceReader,
    PhoneCall,
    TraceAmbiguous,
    TraceNotFound,
    calls_in,
    claimed_in,
)

TO, FROM = "+447700900001", "+447700900002"


def platform(starts: dict[str, int], seen: list[httpx.Request] | None = None) -> httpx.AsyncClient:
    """An ElevenLabs stand-in applying the documented list filters to each start time.

    https://elevenlabs.io/docs/api-reference/conversations/list : ``call_start_after_unix``
    and ``call_start_before_unix`` bound the conversation's start time.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        last = request.url.path.rsplit("/", 1)[-1]
        if last == "conversations":
            after = int(request.url.params.get("call_start_after_unix", 0))
            before = int(request.url.params.get("call_start_before_unix", 2**62))
            listed = [
                {"conversation_id": i, "start_time_unix_secs": t}
                for i, t in starts.items()
                if after <= t <= before
            ]
            return httpx.Response(200, json={"conversations": listed, "has_more": False})
        phone = {
            "direction": "inbound",
            "agent_number": TO,
            "external_number": FROM,
        }
        return httpx.Response(
            200, json={"conversation_id": last, "metadata": {"phone_call": phone}}
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


FIRST = PhoneCall("CA1", TO, FROM, dialled_at_unix=1000.0, ended_at_unix=1030.0)
SECOND = PhoneCall("CA2", TO, FROM, dialled_at_unix=1050.0, ended_at_unix=1080.0)
STARTS = {"conv-1": 1004, "conv-2": 1054}


async def test_a_second_call_on_one_pair_is_graded_with_its_own_conversation() -> None:
    finder = ElevenLabsNumberTimeFinder("key", client=platform(STARTS))
    assert await finder.find(FIRST) == "conv-1"
    assert await finder.find(SECOND) == "conv-2"


async def test_a_conversation_an_earlier_call_took_is_not_offered_to_the_next() -> None:
    # A call so short and a gap so small that the previous conversation is inside the skew.
    short = PhoneCall("CA1", TO, FROM, dialled_at_unix=1000.0, ended_at_unix=1010.0)
    close = PhoneCall("CA2", TO, FROM, dialled_at_unix=1018.0, ended_at_unix=1040.0)
    starts = {"conv-1": 1004}
    finder = ElevenLabsNumberTimeFinder("key", client=platform(starts))
    assert await finder.find(short) == "conv-1"
    starts["conv-2"] = 1022  # the second call happens after the first was graded
    assert await finder.find(close) == "conv-2"

    # Without that memory the two cannot be told apart, and the finder refuses to guess.
    forgetful = ElevenLabsNumberTimeFinder("key", client=platform(starts))
    with pytest.raises(TraceAmbiguous, match="refusing to guess"):
        await forgetful.find(close)


async def test_conversations_already_graded_in_a_run_directory_are_claimed(tmp_path: Path) -> None:
    (tmp_path / "run-001.json").write_text('{"trace": {"call_ref": "conv-1"}}')
    (tmp_path / "run-002.json").write_text('{"trace": null}')
    (tmp_path / "run-003.json").write_text("{torn")
    assert claimed_in(tmp_path) == {"conv-1"}
    close = PhoneCall("CA2", TO, FROM, dialled_at_unix=1018.0, ended_at_unix=1040.0)
    finder = ElevenLabsNumberTimeFinder("key", client=platform({"conv-1": 1004, "conv-2": 1022}))
    finder.claim(claimed_in(tmp_path))
    assert await finder.find(close) == "conv-2"


async def test_the_window_is_the_calls_own_span_plus_a_small_skew() -> None:
    seen: list[httpx.Request] = []
    finder = ElevenLabsNumberTimeFinder("key", client=platform(STARTS, seen))
    await finder.find(SECOND)
    listing = seen[0].url.params
    assert (listing["call_start_after_unix"], listing["call_start_before_unix"]) == ("1035", "1095")


async def test_two_matches_stop_the_lookup_at_once_and_one_is_never_picked() -> None:
    asked = 0

    class Two:
        async def find(self, call: PhoneCall) -> str:
            nonlocal asked
            asked += 1
            raise TraceAmbiguous("trace not found: 2 conversations; refusing to guess")

    class Inner:
        async def read(self, call_ref: str) -> Trace:
            raise AssertionError("must not read a trace that was never found")

    async def never(_: float) -> None:
        raise AssertionError("must not wait for an ambiguity to clear")

    reader = LookupTraceReader(Two(), Inner(), lambda ref: SECOND, wait=never)
    with pytest.raises(TraceNotFound, match="refusing to guess"):
        await reader.read("CA2")
    assert asked == 1


async def test_a_missing_trace_is_looked_for_a_bounded_number_of_times_with_backoff() -> None:
    clock = [0.0]
    pauses: list[float] = []
    asked = 0

    class Nothing:
        async def find(self, call: PhoneCall) -> str:
            nonlocal asked
            asked += 1
            clock[0] += 4.0  # each lookup itself takes time
            raise TraceNotFound("trace not found: nothing yet")

    async def wait(seconds: float) -> None:
        pauses.append(seconds)
        clock[0] += seconds

    class Inner:
        async def read(self, call_ref: str) -> Any:
            raise AssertionError

    reader = LookupTraceReader(
        Nothing(), Inner(), lambda ref: SECOND, find_wait_s=45.0, wait=wait, clock=lambda: clock[0]
    )
    with pytest.raises(TraceNotFound):
        await reader.read("CA2")
    assert pauses[:4] == [2.0, 4.0, 8.0, 10.0]
    assert asked <= 6
    assert clock[0] <= 45.0 + 10.0 + 4.0, "the allowance counts the lookups, not only the pauses"


# ----- regrade --reread: another call's conversation is never taken --------------


class Finished:
    """The platform's trace reader: a finished trace under whatever id it is asked for."""

    async def read(self, call_ref: str) -> Trace:
        return Trace(call_ref=call_ref, final=True)


async def _no_wait(_: float) -> None:
    return None


def stored_run(
    directory: Path,
    index: int,
    *,
    carrier: str,
    dialled: float,
    ended: float,
    conversation: str = "",
    answered: bool = True,
) -> Path:
    record = RunRecord(
        scenario="lookup",
        call_ref=carrier,
        ended="agent hung up" if answered else "not answered: no-answer",
        timeline=[{"kind": "agent", "text": "hello"}],
    )
    payload: dict[str, Any] = {
        "record": record.to_json(),
        "trace": Trace(call_ref=conversation, final=True).to_json() if conversation else None,
        "trace_error": "" if conversation else "TraceNotFound('trace not found')",
        "phone": {
            "to_number": TO,
            "from_number": FROM,
            "dialled_at_unix": dialled,
            "stream_started_at_unix": dialled + 3 if answered else 0.0,
            "ended_at_unix": ended,
        },
    }
    path = directory / f"run-{index:03d}.json"
    write_run(path, payload)
    return path


def reread_reader(directory: Path, starts: dict[str, int]) -> LookupTraceReader:
    finder = ElevenLabsNumberTimeFinder("key", client=platform(starts))
    return LookupTraceReader(
        finder, Finished(), calls_in(directory), find_wait_s=0.0, wait=_no_wait
    )


def trace_of(path: Path) -> str | None:
    trace = json.loads(path.read_text(encoding="utf-8"))["trace"]
    return trace["call_ref"] if trace else None


async def test_rereading_a_call_with_no_conversation_does_not_take_the_next_calls(
    tmp_path: Path,
) -> None:
    # Call 1 connected but the platform never filed it. Call 2 was dialled ten seconds after
    # call 1 ended and its conversation (conv-2) started three seconds into it.
    first = stored_run(tmp_path, 1, carrier="CA1", dialled=1000, ended=1060)
    second = stored_run(tmp_path, 2, carrier="CA2", dialled=1070, ended=1100, conversation="conv-2")
    fetched = await reread_missing_traces(tmp_path, reread_reader(tmp_path, {"conv-2": 1073}))
    assert fetched == 0
    assert trace_of(first) is None, "call 1 must stay ungraded, not take call 2's conversation"
    assert trace_of(second) == "conv-2"


async def test_rereading_a_call_nobody_answered_does_not_take_a_later_calls_conversation(
    tmp_path: Path,
) -> None:
    # No end was recorded for the unanswered call 3; call 4 was dialled 90 s later.
    third = stored_run(tmp_path, 3, carrier="CA3", dialled=2000, ended=0, answered=False)
    fourth = stored_run(tmp_path, 4, carrier="CA4", dialled=2090, ended=2120, conversation="conv-4")
    fetched = await reread_missing_traces(tmp_path, reread_reader(tmp_path, {"conv-4": 2093}))
    assert fetched == 0
    assert trace_of(third) is None
    assert trace_of(fourth) == "conv-4"


async def test_reread_all_keeps_a_runs_own_conversation(tmp_path: Path) -> None:
    one = stored_run(tmp_path, 1, carrier="CA1", dialled=1000, ended=1030, conversation="conv-1")
    two = stored_run(tmp_path, 2, carrier="CA2", dialled=1050, ended=1080, conversation="conv-2")
    reader = reread_reader(tmp_path, {"conv-1": 1004, "conv-2": 1054})
    assert await reread_missing_traces(tmp_path, reader, every=True) == 2
    assert (trace_of(one), trace_of(two)) == ("conv-1", "conv-2")


async def test_a_trace_that_was_not_found_is_not_fetched_again_and_again() -> None:
    asked = 0

    class Missing:
        async def read(self, call_ref: str) -> Trace:
            nonlocal asked
            asked += 1
            raise TraceAmbiguous("trace not found: 2 conversations; refusing to guess")

    record = RunRecord(scenario="lookup", call_ref="CA1", ended="agent hung up")
    trace, error = await read_trace_when_ready(Missing(), record, wait=_no_wait)
    assert trace is None and "refusing to guess" in error
    assert asked == 1, "waiting does not remove a second match"

    asked = 0

    class Absent:
        async def read(self, call_ref: str) -> Trace:
            nonlocal asked
            asked += 1
            raise TraceNotFound("trace not found: nothing")

    await read_trace_when_ready(Absent(), record, wait=_no_wait)
    assert asked == 1, "the lookup reader has already waited for the platform"
