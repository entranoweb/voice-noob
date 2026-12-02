"""The agent's ``end_call`` ends a browser or widget session, as it ends a phone call.

Before, the server never closed these sessions: the model said goodbye, the tool
answered ``end_call``, and the socket (and the provider session, and for the
widget its concurrency slot) stayed open until the visitor left. Now the goodbye
is allowed to finish, the client is sent ``call.ended`` and the socket closes.
"""

from __future__ import annotations

import asyncio
import base64
from typing import Any

import pytest
import structlog

from app.api import embed, realtime
from app.core.config import settings
from app.services import end_call as end_call_module
from tests.websocket.test_browser_tools_concurrent import (
    _Client,
    _Connection,
    _until,
)

KINDS = ["browser", "embed"]


class _Session:
    """A provider session whose tools answer from a table."""

    def __init__(self, results: dict[str, dict[str, Any]]) -> None:
        self.connection = _Connection()
        self.results = results
        self.sent: list[tuple[str, str]] = []
        self.logger = structlog.get_logger()

    def observe_event(self, _: Any) -> None:
        return None

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        self.sent.append(("output", event.call_id))
        return self.results[event.name]

    async def request_response(self, event_id: str | None = None) -> None:
        self.sent.append(("create", event_id or ""))

    def creates(self) -> list[str]:
        return [v for k, v in self.sent if k == "create"]


class _ClosingClient(_Client):
    def __init__(self) -> None:
        super().__init__()
        self.payloads: list[dict[str, Any]] = []
        self.closed: int | None = None

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.payloads.append(payload)
        await super().send_json(payload)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = code


_END = {"success": True, "action": "end_call", "reason": "conversation_complete"}


def _tool(call_id: str, name: str) -> dict[str, Any]:
    return {"call_id": call_id, "name": name, "arguments": "{}"}


def _audio(seconds: float) -> str:
    return base64.b64encode(bytes(int(seconds * end_call_module.PCM_BYTES_PER_S))).decode()


def _start(kind: str) -> tuple[_Session, _ClosingClient, asyncio.Task[Any]]:
    session = _Session({"end_call": _END, "check_availability": {"success": True}})
    client = _ClosingClient()
    bridge = {"browser": realtime._bridge_audio_streams, "embed": embed._bridge_embed_streams}
    task = asyncio.create_task(bridge[kind](client, session, structlog.get_logger()))  # type: ignore[arg-type]
    return session, client, task


async def _say_goodbye(session: _Session, *, audio_s: float = 0.0) -> None:
    """The model calls end_call, then speaks the one answer it is asked for."""
    session.connection.push("response.created")
    session.connection.push("response.function_call_arguments.done", **_tool("c1", "end_call"))
    session.connection.push("response.done")
    assert await _until(lambda: len(session.creates()) == 1), "the goodbye was never asked for"
    session.connection.push("response.created")
    if audio_s:
        session.connection.push("response.output_audio.delta", delta=_audio(audio_s))
    session.connection.push("response.done")


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(end_call_module, "FAREWELL_TAIL_S", 0.05)
    monkeypatch.setattr(settings, "CALL_FAREWELL_TIMEOUT_S", 0.6)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_end_call_closes_the_session_and_tells_the_client(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        await _say_goodbye(session)
        assert await _until(lambda: client.closed is not None), "the socket stayed open"
        assert {"type": "call.ended", "reason": "agent_ended"} in client.payloads
        assert client.payloads[-1]["type"] == "call.ended", "events followed the end"
        await asyncio.wait_for(task, 1.0)  # the bridge returns, so the provider session closes
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_goodbye_is_allowed_to_play_before_the_session_closes(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        await _say_goodbye(session, audio_s=0.3)
        assert await _until(lambda: "response.output_audio.delta" in client.events)
        await asyncio.sleep(0.1)
        assert client.closed is None, "closed while the goodbye was still playing"
        assert await _until(lambda: client.closed is not None)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_a_goodbye_that_never_comes_does_not_hold_the_session_open(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        session.connection.push("response.created")
        session.connection.push("response.function_call_arguments.done", **_tool("c1", "end_call"))
        # The provider never delivers the response that was asked for.
        assert await _until(lambda: client.closed is not None, within_s=2.0), (
            "a goodbye that never arrives kept the session open"
        )
        assert {"type": "call.ended", "reason": "agent_ended"} in client.payloads
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_caller_speaking_over_the_goodbye_ends_it_at_once(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        session.connection.push("response.created")
        session.connection.push("response.function_call_arguments.done", **_tool("c1", "end_call"))
        session.connection.push("response.done")
        assert await _until(lambda: len(session.creates()) == 1)
        session.connection.push("response.created")
        session.connection.push("response.output_audio.delta", delta=_audio(30.0))
        session.connection.push("input_audio_buffer.speech_started")
        assert await _until(lambda: client.closed is not None, within_s=0.4), (
            "waited out the goodbye after the caller cut in"
        )
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_another_tool_does_not_end_the_session(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        session.connection.push("response.created")
        session.connection.push(
            "response.function_call_arguments.done", **_tool("c1", "check_availability")
        )
        session.connection.push("response.done")
        assert await _until(lambda: len(session.creates()) == 1)
        session.connection.push("response.created")
        session.connection.push("response.done")
        await asyncio.sleep(1.0)
        assert client.closed is None
        assert "call.ended" not in client.events
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", KINDS)
async def test_the_provider_closing_ends_the_bridge(kind: str) -> None:
    session, client, task = _start(kind)
    try:
        session.connection.end()
        await asyncio.wait_for(task, 1.0)
        assert "call.ended" not in client.events
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
