"""The Synthiq trace reader, on records built from the backend's own response model.

``fixtures/synthiq_call_record_*.json`` are written by
``scripts/synthiq_call_record_fixtures.py`` from ``CallRecordResponse``, not by hand.
No network: the reader gets an ``httpx.MockTransport``.
"""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from synthiq_caller import cli
from synthiq_caller.batch import read_trace_when_ready
from synthiq_caller.traces import synthiq
from synthiq_caller.traces.common import TraceUnavailableError
from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader

FIXTURES = Path(__file__).parent / "fixtures"
CALL_ID = "6f1c2a52-8d0e-4c53-9a43-1d6f0c1b7a10"


def stored(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def reader(handler: Any, **kw: Any) -> synthiq.SynthiqTraceReader:
    return synthiq.SynthiqTraceReader(
        "https://synthiq.invalid/", "tok", transport=httpx.MockTransport(handler), **kw
    )


def args(trace: str) -> argparse.Namespace:
    return argparse.Namespace(trace=trace, env_file=None)


def test_cli_builds_a_synthiq_reader_not_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    # On main "synthiq" fell through to the ElevenLabs reader.
    monkeypatch.setenv("SYNTHIQ_API_URL", "https://synthiq.invalid")
    monkeypatch.setenv("SYNTHIQ_API_TOKEN", "tok")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "x")
    built = cli._trace_reader(args("synthiq"))
    assert isinstance(built, synthiq.SynthiqTraceReader)
    assert not isinstance(built, ElevenLabsTraceReader)


def test_cli_needs_the_url_and_token_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SYNTHIQ_API_URL", raising=False)
    monkeypatch.delenv("SYNTHIQ_API_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="SYNTHIQ_API_URL"):
        cli._trace_reader(args("synthiq"))


def test_cli_refuses_an_unknown_trace_instead_of_defaulting() -> None:
    with pytest.raises(SystemExit, match="unsupported --trace"):
        cli._trace_reader(args("nope"))


def test_fixture_matches_the_backend_response_fields() -> None:
    # The keys of the generated fixture are the model's fields, so a hand edit shows up.
    assert sorted(stored("synthiq_call_record_completed.json")) == stored(
        "synthiq_call_record_fields.json"
    )


def test_a_finished_call_is_refused_with_what_the_backend_lacks() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=stored("synthiq_call_record_completed.json"))

    with pytest.raises(TraceUnavailableError) as caught:
        asyncio.run(reader(handler).read(CALL_ID))
    text = str(caught.value)
    assert "no tool calls" in text and "OpenTelemetry" in text and CALL_ID in text
    assert len(seen) == 1
    assert str(seen[0].url) == f"https://synthiq.invalid/api/v1/calls/{CALL_ID}"
    assert seen[0].headers["authorization"] == "Bearer tok"


def test_no_tool_less_trace_is_ever_returned() -> None:
    # A finished trace with no tool calls would grade "tool must not be called" as a pass.
    with pytest.raises(TraceUnavailableError):
        synthiq.parse_call(stored("synthiq_call_record_completed.json"))


def test_the_batch_leaves_the_call_ungraded_and_says_why() -> None:
    class Record:
        call_ref = CALL_ID
        timeline: list[dict[str, Any]] = []

    handler = lambda request: httpx.Response(  # noqa: E731
        200, json=stored("synthiq_call_record_completed.json")
    )

    async def no_wait(_: float) -> None:
        return None

    trace, why = asyncio.run(
        read_trace_when_ready(reader(handler), Record(), attempts=1, wait=no_wait)  # type: ignore[arg-type]
    )
    assert trace is None
    assert "no tool calls" in why


def test_an_unfinished_call_is_waited_for_then_refused_as_unfinished() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=stored("synthiq_call_record_in_progress.json"))

    with pytest.raises(TraceUnavailableError, match="not finished"):
        asyncio.run(reader(handler, wait_s=0.05, poll_s=0.01).read(CALL_ID))
    assert calls > 1


def test_a_finished_status_is_what_ends_the_wait() -> None:
    answers = [
        stored("synthiq_call_record_in_progress.json"),
        stored("synthiq_call_record_completed.json"),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=answers.pop(0) if len(answers) > 1 else answers[0])

    with pytest.raises(TraceUnavailableError, match="no tool calls"):
        asyncio.run(reader(handler, poll_s=0.01).read(CALL_ID))


def test_a_bad_token_fails_at_once() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(401, json={"detail": "bad"})

    with pytest.raises(httpx.HTTPStatusError):
        asyncio.run(reader(handler, poll_s=0.01).read(CALL_ID))
    assert calls == 1


def test_a_missing_record_is_a_not_found_error() -> None:
    with pytest.raises(RuntimeError, match="not found"):
        asyncio.run(reader(lambda r: httpx.Response(404), wait_s=0.02, poll_s=0.01).read(CALL_ID))


def test_a_carrier_id_is_refused_before_any_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    with pytest.raises(ValueError, match="carrier id"):
        asyncio.run(reader(handler).read("v3:example-call-control-id"))
