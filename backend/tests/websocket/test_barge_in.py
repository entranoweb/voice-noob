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

# ruff: noqa: F811  (fixtures imported from the teardown suite are re-declared as test parameters)

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from typing import Any

import pytest

from app.api import telephony_ws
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


class _Clock:
    """The playback clock, moved by the test: the carrier plays at wall-clock speed."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    async def advance_ms(self, ms: int) -> None:
        # Let the bridge handle the events already pushed before time moves.
        await asyncio.sleep(0.05)
        self.now += ms / 1000


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(telephony_ws, "_playback_now", fake)
    return fake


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


def _response_done() -> None:
    _session().connection.push("response.done", response=None)


def _media(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [f for f in frames if f.get("event") == "media"]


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
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 100)
            _delta("item-a", 60)
            await clock.advance_ms(1000)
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
    async def test_speech_with_nothing_playing_truncates_nothing(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            await clock.advance_ms(1000)
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.3)

        assert truncates == []
        assert _clears(frames) == []

    @pytest.mark.asyncio
    async def test_a_new_item_starts_its_count_from_zero(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 200)
            _delta("item-b", 40, content_index=1)
            await clock.advance_ms(1000)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-b", "content_index": 1, "audio_end_ms": 40}]

    @pytest.mark.asyncio
    async def test_the_same_interruption_is_not_truncated_twice(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 80)
            await clock.advance_ms(1000)
            _speech_started()
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert len(truncates) == 1

    @pytest.mark.asyncio
    async def test_a_response_after_an_interruption_counts_afresh(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 80)
            await clock.advance_ms(1000)
            _speech_started()
            _delta("item-c", 30)
            await clock.advance_ms(1000)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert [(t["item_id"], t["audio_end_ms"]) for t in truncates] == [
            ("item-a", 80),
            ("item-c", 30),
        ]

    @pytest.mark.asyncio
    async def test_the_cut_point_is_what_could_have_played_not_what_was_generated(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        """30 s of audio generated in 3 s; the caller cuts in 5 s after it began."""
        async with open_call.call() as call:
            truncates = _watch_truncates()
            for _ in range(30):
                _delta("item-a", 1000)
                await clock.advance_ms(100)
            await clock.advance_ms(2000)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-a", "content_index": 0, "audio_end_ms": 5000}]

    @pytest.mark.asyncio
    async def test_deltas_in_flight_after_the_cut_are_dropped_and_never_truncated(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 80)
            await clock.advance_ms(1000)
            _speech_started()
            await _settle()
            before = await call.ws.drain(deadline_s=0.2)
            _delta("item-a", 50)
            _delta("item-a", 50)
            _response_done()  # the cancelled response closes after its last delta
            await _settle()
            late = await call.ws.drain(deadline_s=0.2)
            await clock.advance_ms(1000)
            _speech_started()
            await _settle()
            after = await call.ws.drain(deadline_s=0.2)

        assert len(_media(before)) == 1
        assert _media(late) == []
        assert _clears(after) == []
        assert [t["audio_end_ms"] for t in truncates] == [80]

    @pytest.mark.asyncio
    async def test_a_finished_item_that_has_played_out_is_not_an_interruption(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 100)
            _response_done()
            await clock.advance_ms(5000)
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.3)

        assert truncates == []
        assert _clears(frames) == []

    @pytest.mark.asyncio
    async def test_a_finished_response_still_buffered_at_the_carrier_is_cut(
        self,
        open_call: Any,
        clock: _Clock,
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 4000)
            _response_done()
            await clock.advance_ms(1500)
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.3)

        assert truncates == [{"item_id": "item-a", "content_index": 0, "audio_end_ms": 1500}]
        assert len(_clears(frames)) == 1


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestBargeInSeveralItems:
    """One response can carry two audio items; the carrier plays them back to back.

    OpenAI ``conversation.item.truncate``: "to ensure there is not text in the
    context that hasn't been heard by the user", so every item the caller did
    not fully hear is cut, the unheard ones to 0.
    """

    @pytest.mark.asyncio
    async def test_first_item_played_in_full_only_the_second_is_cut_at_its_position(
        self, open_call: Any, clock: _Clock
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 1000)
            _delta("item-b", 2000)
            # A plays 0-1000 ms, B plays 1000-3000 ms; the caller cuts in at 1500.
            await clock.advance_ms(1500)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-b", "content_index": 0, "audio_end_ms": 500}]

    @pytest.mark.asyncio
    async def test_interrupting_the_first_item_cuts_it_and_empties_the_queued_second(
        self, open_call: Any, clock: _Clock
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 3000)
            _delta("item-b", 2000)
            await clock.advance_ms(1200)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [
            {"item_id": "item-a", "content_index": 0, "audio_end_ms": 1200},
            {"item_id": "item-b", "content_index": 0, "audio_end_ms": 0},
        ]

    @pytest.mark.asyncio
    async def test_late_deltas_of_either_item_are_dropped_after_the_cut(
        self, open_call: Any, clock: _Clock
    ) -> None:
        async with open_call.call() as call:
            _watch_truncates()
            _delta("item-a", 3000)
            _delta("item-b", 2000)
            await clock.advance_ms(1200)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)
            _delta("item-a", 50)
            _delta("item-b", 50)
            await _settle()
            late = await call.ws.drain(deadline_s=0.2)

        assert _media(late) == []


@pytest.mark.parametrize("open_call", CARRIERS, indirect=True)
class TestBargeInReviewFixes:
    @pytest.mark.asyncio
    async def test_a_later_delta_of_an_item_that_played_out_keeps_the_audio_already_heard(
        self, open_call: Any, clock: _Clock
    ) -> None:
        """1000 ms at t=0, 1000 ms more at t=2.0 s, cut in at 2.5 s: 1500 ms heard."""
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 1000)
            await clock.advance_ms(2000)
            _delta("item-a", 1000)
            await clock.advance_ms(500)
            _speech_started()
            await _settle()
            await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-a", "content_index": 0, "audio_end_ms": 1500}]

    @pytest.mark.asyncio
    async def test_a_first_item_the_caller_heard_none_of_is_truncated_to_zero(
        self, open_call: Any, clock: _Clock
    ) -> None:
        async with open_call.call() as call:
            truncates = _watch_truncates()
            _delta("item-a", 1000)
            _speech_started()
            await _settle()
            frames = await call.ws.drain(deadline_s=0.2)

        assert truncates == [{"item_id": "item-a", "content_index": 0, "audio_end_ms": 0}]
        assert len(_clears(frames)) == 1
