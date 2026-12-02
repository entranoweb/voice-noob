"""A tool runs only once its response is known to have completed.

OpenAI's server-events reference says ``response.function_call_arguments.done``
is "also emitted when a Response is interrupted, incomplete, or cancelled", so a
caller's barge-in can produce one for a call the model never finished deciding
on. The tool (an SMS, a booking) must not run for it, and no function_call_output
may claim a result for it.

Field names come from the SDK types: ``ResponseFunctionCallArgumentsDoneEvent``
(``response_id``, ``call_id``, ``name``, ``arguments``) and
``ResponseDoneEvent.response`` (``RealtimeResponse.id``, ``.status`` one of
completed / cancelled / failed / incomplete, ``.status_details.reason``).
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.tool_answers import ToolAnswers


class _Log:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def info(self, event: str, **kw: Any) -> None:
        self.records.append(("info", event, kw))

    def warning(self, event: str, **kw: Any) -> None:
        self.records.append(("warning", event, kw))

    def error(self, event: str, **kw: Any) -> None:
        self.records.append(("error", event, kw))

    def exception(self, event: str, **kw: Any) -> None:
        self.records.append(("error", event, kw))

    def dropped(self) -> list[dict[str, Any]]:
        return [kw for _, e, kw in self.records if e == "tool_call_dropped_incomplete_response"]


class _Session:
    def __init__(self) -> None:
        self.executed: list[str] = []
        self.outputs: list[str] = []
        self.creates: list[str] = []

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        self.executed.append(event.call_id)
        self.outputs.append(event.call_id)
        return {"success": True}

    async def request_response(self, event_id: str | None = None) -> None:
        self.creates.append(event_id or "")


def _args_done(call_id: str, response_id: str = "resp_1") -> Any:
    return SimpleNamespace(
        type="response.function_call_arguments.done",
        response_id=response_id,
        call_id=call_id,
        name="send_sms",
        arguments="{}",
    )


def _response_done(status: str, response_id: str = "resp_1", reason: str | None = None) -> Any:
    return SimpleNamespace(
        type="response.done",
        response=SimpleNamespace(
            id=response_id,
            status=status,
            status_details=SimpleNamespace(reason=reason) if reason else None,
            output=[],
        ),
    )


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


def _make() -> tuple[ToolAnswers, _Session, _Log]:
    session, log = _Session(), _Log()
    return ToolAnswers(realtime_session=session, log=log), session, log  # type: ignore[arg-type]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["cancelled", "incomplete", "failed"])
async def test_a_call_from_a_response_that_did_not_complete_never_runs(status: str) -> None:
    tools, session, log = _make()
    await tools.handle(_args_done("c1"))
    await tools.handle(_response_done(status, reason="turn_detected"))
    await _drain()

    assert session.executed == [], "the tool ran for a response that did not complete"
    assert session.outputs == [], "an output was sent for a call that never ran"
    assert session.creates == [], "the model was asked to answer a result that does not exist"
    assert [d["reason"] for d in log.dropped()] == [status]
    assert log.dropped()[0]["tool_call_id"] == "c1"
    await tools.cancel()


@pytest.mark.asyncio
async def test_a_call_runs_once_its_response_completes_and_is_answered_once() -> None:
    tools, session, _ = _make()
    await tools.handle(_args_done("c1"))
    await _drain()
    assert session.executed == [], "the tool ran before its response was known complete"

    await tools.handle(_response_done("completed"))
    await _drain()
    assert session.executed == ["c1"]
    assert len(session.creates) == 1
    await tools.cancel()


@pytest.mark.asyncio
async def test_only_the_calls_of_the_finished_response_are_released() -> None:
    tools, session, log = _make()
    await tools.handle(_args_done("c1", "resp_1"))
    await tools.handle(_args_done("c2", "resp_2"))
    await tools.handle(_response_done("cancelled", "resp_1"))
    await tools.handle(_response_done("completed", "resp_2"))
    await _drain()

    assert session.executed == ["c2"]
    assert [d["tool_call_id"] for d in log.dropped()] == ["c1"]
    await tools.cancel()


@pytest.mark.asyncio
async def test_a_call_seen_twice_runs_once() -> None:
    tools, session, _ = _make()
    await tools.handle(_args_done("c1"))
    await tools.handle(_args_done("c1"))
    await tools.handle(_response_done("completed"))
    await tools.handle(_args_done("c1"))
    await tools.handle(_response_done("completed"))
    await _drain()

    assert session.executed == ["c1"]
    await tools.cancel()


@pytest.mark.asyncio
async def test_a_completed_response_whose_item_is_incomplete_drops_that_call() -> None:
    tools, session, log = _make()
    await tools.handle(_args_done("c1"))
    done = _response_done("completed")
    done.response.output = [
        SimpleNamespace(type="function_call", call_id="c1", status="incomplete")
    ]
    await tools.handle(done)
    await _drain()

    assert session.executed == []
    assert [d["reason"] for d in log.dropped()] == ["item_incomplete"]
    await tools.cancel()


@pytest.mark.asyncio
async def test_teardown_drops_what_is_still_held() -> None:
    tools, session, log = _make()
    await tools.handle(_args_done("c1"))
    await tools.cancel()
    await tools.handle(_response_done("completed"))
    await _drain()

    assert session.executed == [], "a held call ran after the session was torn down"
    assert [d["reason"] for d in log.dropped()] == ["session_closed"]
    assert tools._held == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["browser", "embed", "loop"])
async def test_the_event_loops_drop_a_cancelled_responses_call(kind: str) -> None:
    from tests.websocket.test_browser_tools_concurrent import _call, _running, _until

    async with _running(kind) as (session, _):
        session.connection.push("response.created")
        session.connection.push(
            "response.function_call_arguments.done", response_id="r1", **_call("c1")
        )
        session.connection.push("response.done", response=_response_done("cancelled").response)
        session.connection.push("response.created")
        session.connection.push(
            "response.function_call_arguments.done", response_id="r2", **_call("c2")
        )
        session.connection.push(
            "response.done", response=_response_done("completed", "r2").response
        )

        assert await _until(lambda: session.started == ["c2"])
        await asyncio.sleep(0.05)
        assert session.started == ["c2"], "the cancelled response's tool ran"
        session.gate("c2").set()
        assert await _until(lambda: ("output", "c2") in session.sent)
        assert ("output", "c1") not in session.sent
