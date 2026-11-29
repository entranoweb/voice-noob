"""When the caller talks over the agent, the agent stops and the model knows how much was heard.

Server VAD cancels the response upstream, but the carrier has already buffered
the audio it was sent and keeps playing it. Two things are owed on
``input_audio_buffer.speech_started``: flush the carrier's playback, and tell
the model, with ``conversation.item.truncate``, where in the assistant item the
caller actually cut in, so the transcript it keeps does not claim words that
were never heard.

``audio_end_ms`` is the audio SENT to the carrier for that item: µ-law at 8 kHz
is 8 bytes per millisecond. It must never exceed what was sent (the model
rejects a truncation past the item's real length).

Everything here is fakes, no network. The model side is the teardown suite's
scripted session; the truncate call is recorded on its connection.

Event shapes: OpenAI ``conversation.item.truncate`` (client event) and
``response.output_audio.delta`` (server event, carries ``item_id`` and
``content_index``); Twilio ``clear`` (media stream websocket message).
"""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from typing import Any

import pytest

from tests.websocket.test_call_bridge_teardown import (
    CARRIERS,
    _session,
    inbound_call_env,  # noqa: F401
    limits,  # noqa: F401
    open_call,  # noqa: F401
    registry,  # noqa: F401
    twilio_env,  # noqa: F401
)

MS = 8  # bytes of 8 kHz µ-law per millisecond


class _Item:
    def __init__(self) -> None:
        self.truncates: list[dict[str, Any]] = []

    async def truncate(self, **kwargs: Any) -> None:
        self.truncates.append(kwargs)


def _audio(ms: int) -> str:
    return base64.b64encode(b"\xff" * (ms * MS)).decode()


def _watch_truncates() -> list[dict[str, Any]]:
    item = _Item()
    _session().connection.conversation = SimpleNamespace(item=item)
    return item.truncates


def _delta(item_id: str, ms: int, content_index: int = 0) -> None:
    _session().connection.push(
        "response.output_audio.delta",
        item_id=item_id,
        content_index=content_index,
        delta=_audio(ms),
    )


def _speech_started() -> None:
    _session().connection.push("input_audio_buffer.speech_started", item_id="user-1")


async def _settle() -> None:
    await asyncio.sleep(0.15)


def _clears(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in frames if f.get("event") == "clear"]


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestBargeIn:
    @pytest.mark.asyncio
    async def test_interrupting_playback_truncates_at_exactly_the_audio_sent(
        self,
        open_call: Any,  # noqa: F811
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 100)
            _delta("item-a", 60)
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.3)

        assert truncates == [{"item_id": "item-a", "content_index": 0, "audio_end_ms": 160}]
        # Both carriers are told to flush what they have buffered.
        clears = _clears(frames)
        assert len(clears) == 1
        if open_call.carrier_name == "twilio":
            assert clears[0] == {"event": "clear", "streamSid": "MZ1"}
        else:
            assert clears[0] == {"event": "clear"}

    @pytest.mark.asyncio
    async def test_speech_with_nothing_playing_truncates_nothing(self, open_call: Any) -> None:  # noqa: F811
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.3)

        assert truncates == []
        assert _clears(frames) == []

    @pytest.mark.asyncio
    async def test_a_new_item_starts_its_count_from_zero(self, open_call: Any) -> None:  # noqa: F811
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 200)
            _delta("item-b", 40, content_index=1)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-b", "content_index": 1, "audio_end_ms": 40}]

    @pytest.mark.asyncio
    async def test_the_same_interruption_is_not_truncated_twice(self, open_call: Any) -> None:  # noqa: F811
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 80)
            _speech_started()
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert len(truncates) == 1

    @pytest.mark.asyncio
    async def test_a_response_after_an_interruption_counts_afresh(self, open_call: Any) -> None:  # noqa: F811
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 80)
            _speech_started()
            _delta("item-c", 30)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert [(t["item_id"], t["audio_end_ms"]) for t in truncates] == [
            ("item-a", 80),
            ("item-c", 30),
        ]
