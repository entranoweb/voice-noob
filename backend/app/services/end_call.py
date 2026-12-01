"""End a browser or embed realtime session after the agent's ``end_call``.

The phone bridge hangs up on the carrier. A browser or widget socket has no
carrier, and nothing closed it: the session stayed open (holding its provider
session and, for the widget, its concurrency slot) until the visitor closed the
page. Here the server ends it, with the phone path's rules: the goodbye (the one
response asked for after the tool's output) is allowed to finish and to play,
bounded by ``CALL_FAREWELL_TIMEOUT_S``; a caller speaking over it ends the wait
at once; and the client is told why before the socket closes.

``ToolAnswers`` decides when the model is asked to speak and is left as it is.
``EndCallSession`` stands between it and the real session to see two things it
does not report: that a tool returned ``end_call``, and which
``response.create`` it then sent (that response is the goodbye).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

from app.core.config import settings

if TYPE_CHECKING:
    from app.services.gpt_realtime import GPTRealtimeSession

# What the client is sent just before the socket closes.
CALL_ENDED_EVENT = "call.ended"
END_REASON_AGENT_ENDED = "agent_ended"
# Realtime GA ``audio/pcm`` is 16-bit mono at 24 kHz.
PCM_BYTES_PER_S = 48_000
# Slack after the last queued sample has played, as the phone path's FAREWELL_TAIL_S.
FAREWELL_TAIL_S = 0.8


class EndCallSession:
    """The session as ``ToolAnswers`` sees it, plus the end-of-call state."""

    def __init__(self, session: GPTRealtimeSession, *, log: Any) -> None:
        self._session = session
        self._log = log
        self.ended = asyncio.Event()
        self.reason: str | None = None
        self._end_requested = False
        self._farewell_id: str | None = None
        self._farewell_seen = False
        self._farewell_started_at: float | None = None
        self._farewell_audio_s = 0.0
        self._deadline: asyncio.Task[None] | None = None
        self._drain: asyncio.Task[None] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._session, name)

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        result = await self._session.execute_function_call(event)
        if result.get("action") == "end_call" and not self._end_requested:
            self._log.info("end_call_action_received", reason=result.get("reason"))
            self._end_requested = True
            self._start_deadline()
        return result

    async def request_response(self, event_id: str | None = None) -> None:
        if self._end_requested and not self.ended.is_set() and self._drain is None:
            # Before the await: response.created can be handled while it sends.
            self._farewell_id = event_id
            self._farewell_seen = False
            self._farewell_audio_s = 0.0
            self._farewell_started_at = None
            self._start_deadline()
        await self._session.request_response(event_id=event_id)

    def observe(self, event: Any) -> None:
        """Take the provider events that move the goodbye along."""
        if not self._end_requested or self.ended.is_set():
            return
        kind = getattr(event, "type", None)
        if kind == "response.created" and self._farewell_id and not self._farewell_seen:
            self._farewell_seen = True
        elif kind == "response.output_audio.delta" and self._farewell_seen:
            self._count_audio(event)
        elif kind == "response.done" and self._farewell_seen and self._drain is None:
            self._drain = asyncio.create_task(self._finish_after_playback(), name="end_call_drain")
        elif kind == "input_audio_buffer.speech_started" and self._farewell_seen:
            # The caller talked over the goodbye: nothing left to wait for.
            self._end("farewell_interrupted")
        elif kind == "error" and self._farewell_id:
            error = getattr(event, "error", None)
            if getattr(error, "event_id", None) == self._farewell_id:
                self._farewell_id = (
                    None  # rejected: ToolAnswers asks again, or the deadline ends it
                )

    def _count_audio(self, event: Any) -> None:
        delta = getattr(event, "delta", None)
        if not isinstance(delta, str):
            return
        if self._farewell_started_at is None:
            self._farewell_started_at = time.monotonic()
        self._farewell_audio_s += (len(delta) * 3 // 4) / PCM_BYTES_PER_S

    async def _finish_after_playback(self) -> None:
        # The audio arrives far faster than it plays; the client is still
        # playing it when the response is done.
        started = self._farewell_started_at
        elapsed = time.monotonic() - started if started is not None else 0.0
        await asyncio.sleep(max(0.0, self._farewell_audio_s - elapsed) + FAREWELL_TAIL_S)
        self._end("farewell_played")

    def _start_deadline(self) -> None:
        if self._deadline is not None:
            self._deadline.cancel()
        self._deadline = asyncio.create_task(self._deadline_expired(), name="end_call_deadline")

    async def _deadline_expired(self) -> None:
        await asyncio.sleep(settings.CALL_FAREWELL_TIMEOUT_S)
        self._log.warning("farewell_timed_out", timeout_s=settings.CALL_FAREWELL_TIMEOUT_S)
        self._end("farewell_timeout")

    def _end(self, why: str) -> None:
        if self.ended.is_set():
            return
        self._log.info("ending_call_after_response_complete", why=why)
        self.reason = END_REASON_AGENT_ENDED
        self.ended.set()

    async def cancel(self) -> None:
        tasks = [t for t in (self._deadline, self._drain) if t is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task


async def end_when_agent_hangs_up(
    client_ws: Any,
    end: EndCallSession,
    work: list[asyncio.Task[Any]],
    *,
    log: Any,
) -> bool:
    """Wait for the end, tell the client, close the socket, stop ``work``.

    Returns True when the agent ended the call, False when ``work`` finished
    first (the client left, or the provider session closed).
    """
    ended = asyncio.create_task(end.ended.wait(), name="end_call_wait")
    try:
        await asyncio.wait([ended, *work], return_when=asyncio.FIRST_COMPLETED)
        if not end.ended.is_set():
            return False
        with contextlib.suppress(Exception):
            await client_ws.send_json({"type": CALL_ENDED_EVENT, "reason": end.reason})
        with contextlib.suppress(Exception):
            await client_ws.close(code=1000, reason="Call ended")
        log.info("call_ended", reason=end.reason)
        return True
    finally:
        ended.cancel()
        for task in work:
            task.cancel()
        await asyncio.gather(ended, *work, return_exceptions=True)
        await end.cancel()
