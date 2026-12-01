"""The browser and embed loops run tools beside the event loop, not inside it.

A tool that takes seconds (a CRM or calendar request) used to stop the loop that
reads the model's events: no audio delta, no caller-speech event, no provider
error was handled until it returned, and several calls in one response ran one
after another. Here a tool is held open and the next event must still be handled.
"""

from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest
import structlog

from app.api import embed, realtime
from app.services.gpt_realtime import GPTRealtimeSession
from app.services.tool_answers import ToolAnswers

WAIT_S = 1.0


class _Connection:
    """A model connection the test pushes events into."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[Any] = asyncio.Queue()

    def push(self, event_type: str, **fields: Any) -> None:
        self.queue.put_nowait(SimpleNamespace(type=event_type, **fields))

    def end(self) -> None:
        self.queue.put_nowait(None)

    def __aiter__(self) -> _Connection:
        return self

    async def __anext__(self) -> Any:
        item = await self.queue.get()
        if item is None:
            raise StopAsyncIteration
        return item


class _Session:
    """Stands in for GPTRealtimeSession: tools wait on a gate per call id."""

    def __init__(self) -> None:
        self.connection = _Connection()
        self.gates: dict[str, asyncio.Event] = {}
        self.sent: list[tuple[str, str]] = []
        self.started: list[str] = []
        self.logger = structlog.get_logger()

    def gate(self, call_id: str) -> asyncio.Event:
        return self.gates.setdefault(call_id, asyncio.Event())

    def observe_event(self, _: Any) -> None:
        return None

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        self.started.append(event.call_id)
        await self.gate(event.call_id).wait()
        self.sent.append(("output", event.call_id))
        return {"success": True}

    async def request_response(self, event_id: str | None = None) -> None:
        self.sent.append(("create", event_id or ""))

    async def handle_function_call_event(self, event: Any) -> dict[str, Any]:
        result = await self.execute_function_call(event)
        await self.request_response()
        return result

    def creates(self) -> list[str]:
        return [value for kind, value in self.sent if kind == "create"]


class _Client:
    def __init__(self) -> None:
        self.events: list[str] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.events.append(payload["type"])

    async def receive(self) -> dict[str, Any]:
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover

    async def send_bytes(self, _: bytes) -> None:
        return None


def _call(call_id: str) -> dict[str, Any]:
    return {"call_id": call_id, "name": "check_availability", "arguments": "{}"}


async def _until(predicate: Any, within_s: float = WAIT_S) -> bool:
    deadline = asyncio.get_running_loop().time() + within_s
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


@contextlib.asynccontextmanager
async def _running(kind: str) -> Any:
    session = _Session()
    client = _Client()
    log = structlog.get_logger()
    bridge = {"browser": realtime._bridge_audio_streams, "embed": embed._bridge_embed_streams}
    if kind == "loop":
        task = asyncio.create_task(GPTRealtimeSession.process_realtime_events(session))  # type: ignore[arg-type]
        client.events = []
    else:
        task = asyncio.create_task(bridge[kind](client, session, log))  # type: ignore[arg-type]
    try:
        yield session, client
    finally:
        for gate in session.gates.values():
            gate.set()
        session.connection.end()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed"])
async def test_an_event_is_forwarded_while_a_tool_is_still_running(kind: str) -> None:
    async with _running(kind) as (session, client):
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        assert await _until(lambda: session.started == ["c1"])
        session.connection.push("response.output_audio.delta", delta="AA==")

        assert await _until(lambda: "response.output_audio.delta" in client.events), (
            "the audio delta waited behind the running tool"
        )
        assert session.sent == [], "the tool had not finished"


@pytest.mark.asyncio
async def test_the_session_event_loop_keeps_reading_while_a_tool_runs() -> None:
    async with _running("loop") as (session, _):
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        assert await _until(lambda: session.started == ["c1"])
        session.connection.push("response.function_call_arguments.done", **_call("c2"))

        assert await _until(lambda: session.started == ["c1", "c2"]), (
            "the second call was not read until the first tool finished"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed"])
async def test_calls_in_one_response_run_together_and_get_one_answer(kind: str) -> None:
    async with _running(kind) as (session, _):
        session.connection.push("response.created")
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        session.connection.push("response.function_call_arguments.done", **_call("c2"))
        assert await _until(lambda: set(session.started) == {"c1", "c2"}), (
            "the second tool did not start until the first finished"
        )

        session.gate("c2").set()
        assert await _until(lambda: ("output", "c2") in session.sent)
        session.gate("c1").set()
        assert await _until(lambda: ("output", "c1") in session.sent)
        session.connection.push("response.done")

        assert await _until(lambda: len(session.creates()) == 1)
        await asyncio.sleep(0.05)
        creates = session.creates()
        assert len(creates) == 1
        assert creates[0].startswith("tool-answer-"), "the create carries no event_id"
        assert session.sent.index(("create", creates[0])) > session.sent.index(("output", "c1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed"])
async def test_no_answer_is_asked_for_while_a_response_is_active(kind: str) -> None:
    async with _running(kind) as (session, _):
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        assert await _until(lambda: session.started == ["c1"])
        session.connection.push("response.created")  # the model starts talking
        await asyncio.sleep(0.05)
        session.gate("c1").set()
        assert await _until(lambda: ("output", "c1") in session.sent)
        await asyncio.sleep(0.1)
        assert session.creates() == [], "a response.create went out over an active response"

        session.connection.push("response.done")
        assert await _until(lambda: len(session.creates()) == 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed"])
async def test_a_rejected_answer_is_asked_for_again(kind: str) -> None:
    async with _running(kind) as (session, _):
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        session.gate("c1").set()
        assert await _until(lambda: len(session.creates()) == 1)
        first = session.creates()[0]

        session.connection.push(
            "error", error=SimpleNamespace(event_id=first, code="invalid_value", message="x")
        )
        assert await _until(lambda: len(session.creates()) == 2), "the rejected answer was lost"
        assert session.creates()[1] != first


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed"])
async def test_an_answer_not_yet_asked_for_is_dropped_when_the_caller_speaks(kind: str) -> None:
    async with _running(kind) as (session, _):
        session.connection.push("response.function_call_arguments.done", **_call("c1"))
        assert await _until(lambda: session.started == ["c1"])
        session.connection.push("input_audio_buffer.speech_started")
        await asyncio.sleep(0.05)
        session.gate("c1").set()
        assert await _until(lambda: ("output", "c1") in session.sent)
        session.connection.push("input_audio_buffer.speech_stopped")
        await asyncio.sleep(0.1)
        assert session.creates() == [], "the answer talked over the caller's turn"


@pytest.mark.asyncio
async def test_tools_still_running_are_cancelled_when_the_loop_ends() -> None:
    session = _Session()
    tools = ToolAnswers(realtime_session=session, log=structlog.get_logger())  # type: ignore[arg-type]
    tools.start(SimpleNamespace(call_id="c1", name="x", arguments="{}"))
    assert await _until(lambda: session.started == ["c1"])
    await tools.cancel()
    assert session.sent == []
