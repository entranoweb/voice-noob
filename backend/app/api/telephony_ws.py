"""Telephony WebSocket endpoints for Twilio and Telnyx media streaming.

These WebSocket endpoints handle the audio streams from Twilio and Telnyx,
connecting them to our AI voice agent pipeline.

Neither endpoint serves a connection that cannot present the stream token the
answering webhook minted for this agent and this call (``app.core.stream_token``).
Before that, knowing an agent's UUID was enough to open a conversation with it,
tools included. The check runs before the agent is loaded, before any database
read, and before a realtime session is opened, so a refused connection costs
nothing and learns nothing — not even whether the agent exists.

The two carriers deliver the token differently, so the two endpoints check it
at different moments:

* **Telnyx** keeps the stream URL's query string, so the token is there and the
  connection is refused before it is accepted.
* **Twilio** drops the query string and delivers custom values in the start
  frame, so the socket has to be accepted first; the token is then required in
  the first start frame, within a deadline, before anything else happens.

A bad Telnyx token is therefore an HTTP 403 on the upgrade request: the socket
is closed before it is accepted, so no WebSocket close frame is ever sent and
the carrier sees the failed handshake (``STREAM_TOKEN_REJECTED``, 4401, appears
only in the server's own close call and log). That covers a missing, forged,
expired or replayed token, and any token while Redis cannot record its claim.
Only Twilio's refusal is a real close frame, with code 4401.

The row of a call whose stream ends is closed here when no carrier status
callback has closed it first (``finish_call_from_stream``): ``failed`` when our
side ended the call, ``completed`` otherwise. A callback arriving afterwards
finds the call ended and changes nothing.

No database session lives as long as a call. A call lasts minutes, and a
session that has run a statement holds its pooled connection until it commits or
closes, so one held across the audio loop took a connection from every other
request for the whole call: with the pool's size in concurrent calls, webhooks
and the dashboard waited for a call to end. The handlers take a ``DbScope`` and
open a session only for each read or write (loading the agent, the model
session's key lookup, each tool call, each write at teardown), and close it
before awaiting the model or the carrier again.
"""

import asyncio
import base64
import contextlib
import json
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

import structlog
from fastapi import APIRouter, Depends, WebSocket, WebSocketDisconnect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.exceptions import ConnectionClosed

from app.api.telephony import finish_call_from_stream
from app.core.config import settings
from app.core.limits import TRANSCRIPT_MAX_CHARS, truncate_with_marker
from app.core.log_redaction import log_exception
from app.core.stream_token import STREAM_TOKEN_REJECTED, verify_stream_token
from app.core.stream_token_use import claim_stream_token
from app.db.session import DbScope, get_db_scope
from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.workspace import AgentWorkspace
from app.monitoring.audio_turns import AudioTurnRecorder
from app.monitoring.call_trace import CallStatus as TraceCallStatus
from app.monitoring.call_trace import Direction, TerminationReason, ToolOutcome
from app.monitoring.call_trace_emitter import CallTraceEmitter
from app.monitoring.metrics import (
    record_benign_provider_error,
    record_call_completed,
    record_call_failed,
    record_call_initiated,
    record_call_refused,
    record_fatal_provider_error,
    record_first_audio,
)
from app.services.call_admission import SOCKET_CAPACITY_CLOSE, SocketSlot
from app.services.call_context import load_call_context
from app.services.call_registry import (
    heartbeat_call,
    is_shutting_down,
    register_call,
    unregister_call,
)
from app.services.gpt_realtime import (
    GPTRealtimeSession,
    RealtimeConnectError,
    provider_close_error,
    provider_error_fields,
)

router = APIRouter(prefix="/ws/telephony", tags=["telephony-ws"])
logger = structlog.get_logger()

# Constants for event logging
EVENT_LOG_THRESHOLD = 20  # Log first N events, then every 100th

# How long an accepted Twilio socket may stay silent before its start frame.
# Twilio sends `connected` and `start` back to back on connect; anything slower
# than this is not a carrier, and an unauthenticated socket should not be held
# open waiting for one.
STREAM_START_DEADLINE_S = 10.0

# What counts as the call being alive for the idle clock: someone speaking, or
# the agent producing audio or words. Not carrier media frames: those arrive
# every 20 ms for as long as the line is open, silent or not.
ACTIVITY_EVENTS = frozenset(
    {
        "input_audio_buffer.speech_started",
        "input_audio_buffer.speech_stopped",
        "response.output_audio.delta",
        "response.output_audio_transcript.delta",
        "conversation.item.input_audio_transcription.completed",
    }
)


# After the goodbye: how often the playback queue is looked at, and a short tail
# for the carrier's own buffering before the line is dropped.
FAREWELL_POLL_S = 0.1
FAREWELL_MARK = "farewell"
# Used only when no mark echo arrives (the carrier ignoring it, or not echoing
# before the timeline says the audio is done): the carrier's own buffering.
FAREWELL_TAIL_S = 0.8

# Both carriers play 8 kHz µ-law: one byte per sample, 8 samples per millisecond.
ULAW_BYTES_PER_MS = 8


def _playback_now() -> float:
    """The clock playback is measured on. A function so tests can drive it."""
    return time.monotonic()


@dataclass
class _PlayedItem:
    """One assistant audio item (and content part) queued on the carrier."""

    item_id: str
    content_index: int
    first_sent_at: float
    sent_bytes: int = 0
    # Audio of this item already played before the current run of bytes began
    # (the carrier played the queue out, then more of the same item arrived).
    # ``first_sent_at`` is when the current run was queued.
    played_before_ms: int = 0

    @property
    def sent_ms(self) -> int:
        return self.sent_bytes // ULAW_BYTES_PER_MS

    @property
    def queued_ms(self) -> int:
        """Audio of the current run: what the carrier plays from its start."""
        return self.sent_ms - self.played_before_ms


@dataclass
class _Playback:
    """How much of each assistant item the caller can have heard.

    The model produces audio faster than real time, so when the caller cuts in
    the bridge has forwarded more than they heard (30 s of audio in 3 s, caller
    cuts in at 5 s). ``conversation.item.truncate`` takes the point to cut an
    item at, and the carrier plays at wall-clock speed from the first byte, so
    the cut point is the smaller of what was sent and the time elapsed on the
    carrier's playback timeline. Never past what was sent: the model rejects that.

    One response can produce several audio items (A, then B). The carrier plays
    them back to back, so B starts when A's audio ends, not when B's first byte
    was sent. On an interruption the item audible at that moment is cut at its
    played position, items queued behind it that were never heard are cut to 0,
    and items already played in full are left alone: the model's context must
    hold no text the caller did not hear.

    An item that was cut is remembered: deltas of it still in flight when the
    caller spoke are dropped, not forwarded after the clear or counted afresh.
    """

    items: list[_PlayedItem] = field(default_factory=list)
    response_finished: bool = False
    truncated_items: set[str] = field(default_factory=set)

    def is_cut(self, item_id: str | None) -> bool:
        return item_id is not None and item_id in self.truncated_items

    def sent(self, item_id: str | None, content_index: int, byte_count: int) -> None:
        if not item_id or byte_count <= 0 or self.is_cut(item_id):
            return
        now = _playback_now()
        if self.items and now >= self._timeline_end():
            # Everything before this was played in full: nothing left to cut.
            # More of the item that was last playing continues it, so what it
            # already played stays counted.
            last = self.items[-1]
            self.items.clear()
            if (last.item_id, last.content_index) == (item_id, content_index):
                last.played_before_ms = last.sent_ms
                last.first_sent_at = now
                self.items.append(last)
        current = self.items[-1] if self.items else None
        if current is None or (current.item_id, current.content_index) != (item_id, content_index):
            current = _PlayedItem(item_id, content_index, now)
            self.items.append(current)
        self.response_finished = False
        current.sent_bytes += byte_count

    def response_done(self) -> None:
        self.response_finished = True

    def _layout(self) -> list[tuple[_PlayedItem, float]]:
        """Each item with the clock time its audio starts playing, back to back."""
        out: list[tuple[_PlayedItem, float]] = []
        cursor = 0.0
        for entry in self.items:
            start = max(cursor, entry.first_sent_at)
            out.append((entry, start))
            cursor = start + entry.queued_ms / 1000
        return out

    def _timeline_end(self) -> float:
        layout = self._layout()
        if not layout:
            return 0.0
        last, start = layout[-1]
        return start + last.queued_ms / 1000

    def remaining_s(self) -> float:
        """Seconds of what was sent that the carrier has yet to play out."""
        if not self.items:
            return 0.0
        return max(0.0, self._timeline_end() - _playback_now())

    @property
    def active(self) -> bool:
        """Whether the carrier may still be playing any item's audio.

        Not once the response is done and wall-clock playback has caught up with
        everything sent: the caller then heard it all and speaking is a normal
        turn, not an interruption.
        """
        if not self.items or all(i.sent_bytes <= 0 for i in self.items):
            return False
        return not (self.response_finished and _playback_now() >= self._timeline_end())

    def interrupt(self) -> list[tuple[str, int, int]]:
        """(item_id, content_index, audio_end_ms) cuts to send, oldest first.

        Consumes the playback and remembers every cut item, so the same
        interruption cannot truncate twice and its late deltas are dropped.
        """
        if not self.active:
            return []
        now = _playback_now()
        cuts: list[tuple[str, int, int]] = []
        layout = self._layout()
        for index, (entry, start) in enumerate(layout):
            played_ms = entry.played_before_ms + int((now - start) * 1000)
            # An earlier item heard in full stays as it is. The last one is
            # always cut: the model may still be generating it, and its late
            # deltas must be dropped.
            if played_ms >= entry.sent_ms and index < len(layout) - 1:
                continue
            self.truncated_items.add(entry.item_id)
            audio_end_ms = min(max(played_ms, 0), entry.sent_ms)
            cuts.append((entry.item_id, entry.content_index, audio_end_ms))
        self.items.clear()
        return cuts


async def _truncate_to_playback(
    realtime_session: GPTRealtimeSession, playback: _Playback, log: Any
) -> None:
    """Tell the model where the caller cut in on the assistant audio that was queued."""
    cuts = playback.interrupt()
    if not cuts or not realtime_session.connection:
        return
    for item_id, content_index, audio_end_ms in cuts:
        try:
            await realtime_session.connection.conversation.item.truncate(
                item_id=item_id, content_index=content_index, audio_end_ms=audio_end_ms
            )
            log.info("barge_in_truncated", item_id=item_id, audio_end_ms=audio_end_ms)
        except Exception as err:
            log_exception(log, "barge_in_truncate_failed", err)


class _CallClock:
    """How long the call lasted, from the carrier's start frame.

    The frame is when the call began for the caller; the handler's entry is
    earlier by the agent lookup and the model connect, and the wall clock can
    step. Elapsed time is read off the monotonic clock, never negative, and is 0
    for a stream that never announced itself.
    """

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        self._now = now
        self._started: float | None = None

    def start(self) -> None:
        if self._started is None:
            self._started = self._now()

    def elapsed(self) -> float:
        if self._started is None:
            return 0.0
        return max(0.0, self._now() - self._started)


@dataclass
class _BridgeState:
    """What the two directions of one call share.

    ``reason`` is why the call ended, set by whichever side saw it first and
    never overwritten. ``last_activity`` feeds the idle timeout. A tool running
    is tracked so that neither the idle timeout nor a teardown treats the quiet
    of a booking write as the end of the conversation.
    """

    reason: TerminationReason | None = None
    last_activity: float = field(default_factory=time.monotonic)
    tools_in_flight: int = 0
    tools_running: list[str] = field(default_factory=list)
    tools_idle: asyncio.Event = field(default_factory=asyncio.Event)
    # Set when the call has a reason to end, so the bridge notices an ending
    # decided somewhere other than one of its two direction loops (a tool task).
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    # True once the model has confirmed the session configuration
    # (``session.updated``). Until then the session still has its defaults,
    # PCM16 at 24 kHz, and anything said on it reaches a phone line as noise.
    session_ready: bool = False
    # The last ``error`` event the provider sent, benign or not, so a session
    # that never became ready can say what the provider last complained about.
    last_provider_error: dict[str, Any] | None = None
    # When the carrier's ``start`` frame arrived, and whether the first
    # assistant audio sent back has been timed (once per call).
    stream_started_at: float | None = None
    first_audio_timed: bool = False

    def __post_init__(self) -> None:
        self.tools_idle.set()

    def end(self, reason: TerminationReason) -> None:
        if self.reason is None:
            self.reason = reason
        self.ended.set()

    def touch(self) -> None:
        self.last_activity = time.monotonic()

    def stream_started(self) -> None:
        if self.stream_started_at is None:
            self.stream_started_at = time.monotonic()

    def first_audio_sent(self, carrier: str, tier: object) -> None:
        """Time stream start to the first assistant audio handed to the carrier."""
        if self.first_audio_timed or self.stream_started_at is None:
            return
        self.first_audio_timed = True
        record_first_audio(carrier, tier, time.monotonic() - self.stream_started_at)

    def begin_tool(self, name: str = "") -> None:
        self.tools_in_flight += 1
        self.tools_running.append(name)
        self.tools_idle.clear()

    def end_tool(self, name: str = "") -> None:
        self.tools_in_flight -= 1
        self.tools_running.remove(name)
        self.touch()
        if self.tools_in_flight == 0:
            self.tools_idle.set()

    @contextlib.asynccontextmanager
    async def tool_call(self, name: str = "") -> AsyncIterator[None]:
        self.begin_tool(name)
        try:
            yield
        finally:
            self.end_tool(name)


# What uvicorn closes every websocket with when the worker is told to stop
# (SIGTERM): "service restart". No carrier ends a call with it.
_SERVER_RESTART_CLOSE_CODE = 1012


def _carrier_disconnect_reason(disconnect: WebSocketDisconnect) -> TerminationReason:
    """Why a carrier socket went away: the caller, or this server stopping.

    A restart ends the call from our side, so it is not the caller's doing and
    must not be scored as one. No dedicated reason exists for it, and
    ``PIPELINE_ERROR`` is the one that says "our side ended it, do not grade the
    agent on this".
    """
    if disconnect.code == _SERVER_RESTART_CLOSE_CODE:
        return TerminationReason.PIPELINE_ERROR
    return TerminationReason.CALLER_HANGUP


# Ends that are a fault of ours or our provider's, not a conversation.
_FAILURE_REASONS = frozenset(
    {
        TerminationReason.PIPELINE_ERROR,
        TerminationReason.PROVIDER_AUTH_FAILED,
        TerminationReason.PROVIDER_ACCOUNT_ERROR,
        TerminationReason.PROVIDER_UNAVAILABLE,
    }
)


def _our_side_failed(call_failed: bool, termination: TerminationReason) -> bool:
    """Whether the call ended through a fault of ours, as opposed to a conversation.

    An exception in the endpoint, or a bridge that ended the call as
    ``PIPELINE_ERROR`` (the model never became ready, a provider error, a server
    restart). Those are failed calls for the metrics and for the call's row.
    """
    return call_failed or termination in _FAILURE_REASONS


async def _close_call_record(
    *,
    provider: str,
    record_key: str,
    agent_id: str,
    failed: bool,
    duration_seconds: float,
    db_scope: DbScope,
    log: Any,
    failure_reason: TerminationReason | None = None,
) -> None:
    """End the call's row now that its stream has ended, unless a callback did.

    ``failure_reason`` is why a call that failed before its conversation ended
    (the model could not be opened): written to the row beside the close.

    Never raises: the call is over, and a database that fails here must not
    change how the socket is torn down. It runs on a session of its own, so
    nothing a tool or a cancelled write left behind can poison it.
    """
    if not record_key:
        return
    try:
        async with db_scope() as db:
            closed = await finish_call_from_stream(
                db,
                provider=provider,
                provider_call_id=record_key,
                agent_id=uuid.UUID(agent_id),
                failed=failed,
                duration_seconds=max(0, round(duration_seconds)),
            )
            if failure_reason is not None:
                await save_termination_reason(
                    record_key, failure_reason, db, log, uuid.UUID(agent_id)
                )
        log.info("call_record_closed_on_stream_end", closed=closed, failed=failed)
    except Exception:
        log_exception(log, "call_record_close_failed", None)


@dataclass
class _CallRegistration:
    """The registry write for one call, which a cancelled task cannot orphan.

    The registration is issued by the carrier task. A call that dies within
    milliseconds of its start frame has that task cancelled while the write is
    in flight: the key is written (or about to be) and the task never gets to
    note it, so nothing ever removes it and it stalls shutdown drain and inflates
    the active count for the whole TTL. The write therefore runs as its own
    task, shielded from that cancellation, and ``settle`` waits for it so the
    teardown can remove what it wrote.
    """

    task: asyncio.Task[bool] | None = None
    heartbeat: asyncio.Task[None] | None = None

    async def start(self, **call: Any) -> bool:
        """Register; whether the registry took the call (``register_call``'s answer).

        On success a heartbeat keeps the entry alive; ``stop_heartbeat`` ends it.
        """
        self.task = asyncio.create_task(register_call(**call), name="call_registration")
        registered = await asyncio.shield(self.task)
        if registered:
            self.heartbeat = asyncio.create_task(
                heartbeat_call(call["call_id"]), name="call_heartbeat"
            )
        return registered

    async def stop_heartbeat(self) -> None:
        """Cancel the heartbeat and wait until it has stopped. Idempotent.

        Called before the entry is removed, so no beat can follow the removal.
        """
        beat, self.heartbeat = self.heartbeat, None
        if beat is not None:
            beat.cancel()
            await asyncio.wait({beat})

    async def settle(self) -> bool:
        """Wait for the write to land; whether the call is in the registry.

        A second cancellation while waiting is absorbed: this runs in teardown,
        and giving up here would skip the unregister that follows and leave the
        key for its whole TTL. The wait is bounded by the registry's own timeout.
        """
        if self.task is None:
            return False
        while not self.task.done():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({self.task})
        if self.task.cancelled() or self.task.exception() is not None:
            return False
        return self.task.result()


# Error codes the Realtime API raises for a race the call survives: the model was
# asked to respond while it already was, or the buffer was committed with nothing
# in it. The session carries on after either. Everything else, including every
# code not listed here, ends the call. Keep this list small and explicit.
BENIGN_PROVIDER_ERROR_CODES = frozenset(
    {
        "conversation_already_has_active_response",
        "input_audio_buffer_commit_empty",
    }
)


def _provider_error_ends_call(
    event: Any,
    log: Any,
    state: _BridgeState | None = None,
    openai_session_id: str | None = None,
) -> bool:
    """Log an OpenAI Realtime ``error`` event and say whether the call must end.

    The payload is ``{"error": {"type", "code", "message", "param", "event_id"}}``;
    see ``provider_error_fields`` for what is logged. ``log`` carries the call id
    and ``openai_session_id`` is OpenAI's own id for the session, so one line
    joins both sides.

    A code on the benign allowlist is logged at WARNING and counted; anything
    else is logged at ERROR and ends the call.
    """
    code = getattr(getattr(event, "error", None), "code", None)
    fields = provider_error_fields(event, openai_session_id)
    if state is not None:
        state.last_provider_error = fields
    if code in BENIGN_PROVIDER_ERROR_CODES:
        log.warning("realtime_provider_error_ignored", **fields)
        record_benign_provider_error(code)
        return False
    log.error("realtime_provider_error", **fields)
    record_fatal_provider_error(code)
    return True


def _session_ready_left(state: _BridgeState, started: float, now: float, log: Any) -> float | None:
    """Seconds left to wait for ``session.updated``; None once it has arrived.

    The greeting waits on that event. If it never comes the session is still on
    its default audio format, so greeting on it would be noise: at zero this ends
    the call (PIPELINE_ERROR) instead of leaving the caller in silence until the
    idle timeout, which a talking caller keeps resetting.
    """
    if state.session_ready:
        return None
    limit = settings.REALTIME_SESSION_READY_TIMEOUT_S
    left = started + limit - now
    if left <= 0:
        log.error(
            "realtime_session_not_ready",
            timeout_s=limit,
            last_provider_error=state.last_provider_error,
        )
        state.end(TerminationReason.PIPELINE_ERROR)
    return left


async def _run_bridge(
    carrier: Callable[[], Coroutine[Any, Any, None]],
    model: Callable[[], Coroutine[Any, Any, None]],
    *,
    state: _BridgeState,
    websocket: WebSocket,
    log: Any,
) -> TerminationReason:
    """Run both directions of a call until either ends, then end the other.

    ``gather`` waits for both, so a caller who hung up left the model loop
    waiting on a quiet socket (and a model that closed left the carrier loop
    feeding a dead one). ``wait(FIRST_COMPLETED)`` returns on the first, the
    other is cancelled and awaited, and the carrier socket is closed with 1000:
    Telnyx reconnects on any code outside 1000, 1007, 1008 and 1011.

    Also ends the call at ``CALL_MAX_DURATION_S`` and after ``CALL_IDLE_TIMEOUT_S``
    with no conversation. If a tool is running when that happens it is given
    ``CALL_TOOL_GRACE_S`` to finish before being cancelled, so a booking is not
    abandoned half-written.
    """
    carrier_task = asyncio.create_task(carrier(), name="carrier_to_model")
    model_task = asyncio.create_task(model(), name="model_to_carrier")
    ended_task = asyncio.create_task(state.ended.wait(), name="call_ended")
    tasks = {carrier_task, model_task}
    started = time.monotonic()
    max_s = settings.CALL_MAX_DURATION_S
    idle_s = settings.CALL_IDLE_TIMEOUT_S

    try:
        while True:
            now = time.monotonic()
            timeout = started + max_s - now
            if timeout <= 0:
                state.end(TerminationReason.MAX_DURATION)
                log.warning("call_max_duration_reached", max_duration_s=max_s)
                break
            ready_left = _session_ready_left(state, started, now, log)
            if ready_left is not None:
                if ready_left <= 0:
                    break
                timeout = min(timeout, ready_left)
            if idle_s > 0:
                # While a tool runs the line is quiet on purpose. Look again
                # after a full idle period; the tool's end restarts the clock.
                idle_left = idle_s if state.tools_in_flight else state.last_activity + idle_s - now
                if idle_left <= 0:
                    state.end(TerminationReason.SILENCE_TIMEOUT)
                    log.warning("call_idle_timeout_reached", idle_timeout_s=idle_s)
                    break
                timeout = min(timeout, idle_left)

            done, _ = await asyncio.wait(
                {*tasks, ended_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if not done:
                continue
            if model_task in done and state.reason is None:
                # The model socket closed on its own. Nothing the call did.
                log.warning("realtime_session_closed_unexpectedly")
                state.end(TerminationReason.PIPELINE_ERROR)
            state.end(TerminationReason.CALLER_HANGUP)
            break

        pending = [task for task in tasks if not task.done()]
        if model_task in pending and state.tools_in_flight:
            log.info("waiting_for_tool_call_before_teardown", grace_s=settings.CALL_TOOL_GRACE_S)
            try:
                await asyncio.wait_for(state.tools_idle.wait(), settings.CALL_TOOL_GRACE_S)
            except TimeoutError:
                log.warning(
                    "tool_call_cancelled_after_grace",
                    tools=list(state.tools_running),
                    grace_s=settings.CALL_TOOL_GRACE_S,
                )
    finally:
        ended_task.cancel()
        for task in tasks:
            task.cancel()
        await asyncio.gather(ended_task, *tasks, return_exceptions=True)

    with contextlib.suppress(Exception):
        await websocket.close(code=1000, reason="Call ended")

    return state.reason or TerminationReason.UNKNOWN


async def _authorise_twilio_stream(
    websocket: WebSocket,
    agent_id: str,
    log: Any,
) -> dict[str, Any] | None:
    """Read up to the start frame and admit the stream only on a valid token.

    Returns the start frame, which the bridge still needs (it carries the
    stream and call identifiers), or None once the socket has been closed.

    Twilio gives no way to authenticate at the handshake: it strips the query
    string from a ``<Stream>`` URL and sends custom values as
    ``start.customParameters``. So the token is checked on the first start
    frame, against the ``callSid`` that frame announces — the same CallSid the
    signed webhook minted it for. Anything other than `connected` arriving
    before a start frame is refused: audio is not accepted from a stream that
    has not said who it is.
    """
    reason = "no_start_frame"
    try:
        async with asyncio.timeout(STREAM_START_DEADLINE_S):
            while True:
                data = json.loads(await websocket.receive_text())
                if not isinstance(data, dict):
                    reason = "malformed"
                    break
                event = data.get("event", "")
                if event == "connected":
                    continue
                if event != "start":
                    reason = "frame_before_start"
                    break
                start = data.get("start")
                start = start if isinstance(start, dict) else {}
                params = start.get("customParameters")
                token = params.get("token") if isinstance(params, dict) else None
                result = verify_stream_token(
                    token if isinstance(token, str) else None,
                    provider="twilio",
                    agent_id=agent_id,
                    call_id=str(start.get("callSid", "")),
                )
                if not result.ok:
                    reason = result.verdict.value
                    break
                # Valid, and now it has to be the first time it is used: a
                # second stream presenting the same token is refused, and so
                # is this one if Redis cannot record the claim.
                claim = await claim_stream_token(str(token))
                if claim.ok:
                    return data
                reason = claim.value
                break
    except TimeoutError:
        reason = "no_start_frame"
    except WebSocketDisconnect:
        log.info("twilio_websocket_disconnected_before_start")
        return None
    except ValueError:
        # json.JSONDecodeError is a ValueError: a frame that is not JSON.
        reason = "malformed"

    log.warning("twilio_stream_token_rejected", reason=reason)
    with contextlib.suppress(RuntimeError):
        await websocket.close(code=STREAM_TOKEN_REJECTED, reason="Stream token rejected")
    return None


def _emit_call_trace(
    *,
    provider: str,
    call_id: str,
    provider_call_id: str,
    agent_id: str,
    recorder: AudioTurnRecorder,
    call_start_time: float,
    call_duration_s: float,
    failed: bool,
    termination: TerminationReason,
    direction: Direction,
) -> None:
    """Write the call's ``voice.call`` span tree.

    Emitted at the end of the call, with each turn carrying the times it was
    actually measured at rather than the time this ran. Failures here are
    swallowed: losing a trace is a reporting problem, and raising out of a
    finally block after a call has already ended would turn it into a user-facing
    one.
    """
    base_time_ns = int(call_start_time * 1_000_000_000)
    try:
        with CallTraceEmitter(
            call_id=call_id,
            provider=provider,
            provider_call_id=provider_call_id,
            agent_id=agent_id,
            direction=direction,
            engine="openai_realtime",
            carrier=provider,
            # The tree is written once the call has ended, so the root has to be
            # told when the call actually began or it would span only the moment
            # spent writing it, with children starting long before their parent.
            start_time_ns=base_time_ns,
        ) as emitter:
            emitter.record_turns(recorder.conversation(), base_time_ns=base_time_ns)
            for call in recorder.tool_calls():
                emitter.record_tool_call(
                    name=str(call["name"]),
                    outcome=call["outcome"],
                    arguments=call["arguments"],
                    duration_ms=call["duration_ms"],
                    error=call["error"],
                    start_time_ns=base_time_ns + int(float(call["offset_ms"]) * 1_000_000),
                )
            emitter.end(
                status=TraceCallStatus.FAILED if failed else TraceCallStatus.COMPLETED,
                termination_reason=(
                    termination
                    if not failed or termination in _FAILURE_REASONS
                    else TerminationReason.PIPELINE_ERROR
                ),
                duration_ms=call_duration_s * 1000.0,
                end_time_ns=base_time_ns + int(call_duration_s * 1_000_000_000),
            )
    except Exception:  # pragma: no cover - defensive; the emitter does not raise
        log_exception(logger, "call_trace_emit_failed", None, call_id=call_id)


def _record_transcript_event(
    event: Any,
    event_type: str,
    *,
    turns: AudioTurnRecorder,
    realtime_session: GPTRealtimeSession,
    enable_transcript: bool,
) -> bool:
    """Feed a transcript event to the recorder, and to storage if enabled.

    Returns whether the event was one of the transcript events, so the caller's
    dispatch chain can move on.

    The recorder is fed whether or not transcripts are being stored. Storing a
    transcript is a product feature the agent can have switched off; measuring
    the call is not, and the metrics need the text to know who said what.
    """
    if event_type == "conversation.item.input_audio_transcription.completed":
        transcript = getattr(event, "transcript", None)
        if transcript:
            turns.caller_transcript(transcript)
            if enable_transcript:
                realtime_session.add_user_transcript(transcript)
        return True

    if event_type == "response.output_audio_transcript.delta":
        delta = getattr(event, "delta", None)
        if delta:
            turns.agent_transcript_delta(delta)
            if enable_transcript:
                realtime_session.accumulate_assistant_text(delta)
        return True

    if event_type == "response.output_audio_transcript.done":
        if enable_transcript:
            realtime_session.flush_assistant_text()
        return True

    return False


_CALLER_SIDE_EVENT_PREFIXES = (
    "response.",
    "conversation.item.",
    "input_audio_buffer.speech_",
)


def _is_conversational(event_type: str) -> bool:
    """True for an event that only exists once the conversation has started.

    Either side counts: a model response, an item added to the conversation, a
    transcription, or the caller starting or stopping speaking. A caller who
    talks first sends the last three well before any ``response.*``.
    """
    return event_type.startswith(_CALLER_SIDE_EVENT_PREFIXES)


def _receive_failure_reason(
    error: Exception, log: Any, *, conversation_started: bool
) -> TerminationReason:
    """Why the receive loop ended on an exception.

    A provider close that names a refused key, the account or an outage, before
    anything conversational has been seen from either side, is the same failure
    as a refused connect that landed a moment later than the setup send. Once the
    conversation has started (the caller spoke or the model answered) every
    exception stays ``PIPELINE_ERROR``: the provider did connect.
    """
    if isinstance(error, ConnectionClosed) and not conversation_started:
        classified = provider_close_error(error)
        if classified is not None:
            log.error("realtime_closed_before_response", error_code=classified.code)
            return _connect_failure_reason(classified)
    return TerminationReason.PIPELINE_ERROR


def _connect_failure_reason(error: RealtimeConnectError) -> TerminationReason:
    """The fixed reason a refused Realtime handshake is recorded under."""
    if error.key_refused:
        return TerminationReason.PROVIDER_AUTH_FAILED
    if error.account_error:
        return TerminationReason.PROVIDER_ACCOUNT_ERROR
    return TerminationReason.PROVIDER_UNAVAILABLE


async def _close_for_unavailable_model(
    websocket: WebSocket, log: Any, error: RealtimeConnectError
) -> None:
    """End a call whose model could not be reached, without a spoken apology.

    The model is the only thing here that can speak, and it is the thing that
    is down. Nothing is sent on the stream; it is closed with 1011 and a reason
    so the carrier ends the leg instead of holding it open and silent.
    """
    log.error("realtime_unavailable_call_ended", error_code=error.code, status=error.status)
    with contextlib.suppress(Exception):
        await websocket.close(code=1011, reason="Model unavailable")


async def _run_tool_call(
    event: Any,
    *,
    realtime_session: GPTRealtimeSession,
    turns: AudioTurnRecorder,
    log: Any,
    state: _BridgeState | None = None,
) -> bool:
    """Execute a tool the model asked for and record it for the trace.

    Sends the tool's ``function_call_output`` and nothing else: when the model
    answers is decided by ``_ToolCalls``. Returns whether the tool asked for the
    call to end.
    """
    log.info("handling_function_call", tool_call_id=event.call_id, name=event.name)
    started_at = time.monotonic()
    if state is None:
        result = await realtime_session.execute_function_call(event)
    else:
        async with state.tool_call(event.name):
            result = await realtime_session.execute_function_call(event)
    _record_tool_call(turns, event, result, started_at=started_at)

    if result.get("action") == "end_call":
        log.info("end_call_action_received", reason=result.get("reason"))
        return True
    return False


# A create we sent that the provider neither starts (response.created) nor
# rejects (an error event naming it) within this long is treated as lost.
PENDING_RESPONSE_TIMEOUT_S = 5.0
# After the first bound only a warning is logged: the create may well have been
# accepted with response.created merely late, and a second create would make the
# model give the tool result twice. Only when neither response.created nor
# response.done nor a rejection has come this much later (15 s in all) is the
# create treated as lost and the answer asked for again.
PENDING_RESPONSE_HARD_TIMEOUT_S = 10.0
SENT_CREATES_KEPT = 8
ACTIVE_RESPONSE_CODE = "conversation_already_has_active_response"
# How long an end_call answer waits for a caller who started speaking and never
# stopped (a lost speech_stopped, a line that is just noisy) before it goes out.
SPEECH_HOLD_MAX_S = 5.0


class _ToolCalls:
    """Runs a call's tools beside the event loop and sequences the model's answer.

    A tool can take 15 s. Run inline it stops the loop that reads the model's
    events, so the caller's audio, a barge-in and the provider's errors all wait
    behind a CRM request. Here each call is a task and the loop keeps reading.

    Realtime holds one active response. A response can carry several function
    calls; answering each as it finishes (``response.create`` per call) has the
    second rejected with "conversation already has an active response", so the
    model replies without that result. The pattern the API documents is: let the
    response finish, send every call's ``function_call_output``, then send one
    ``response.create``. So the model is asked to speak only when no call is
    outstanding AND no response is active; the outputs themselves go out as
    each tool finishes.

    ``end_call`` is not a hang-up. The model's answer to its output is the
    goodbye, so the call ends only after that response is generated, sent, and
    the carrier has played what was queued (see ``_hang_up_after_farewell``).
    """

    def __init__(
        self,
        *,
        realtime_session: GPTRealtimeSession,
        state: _BridgeState,
        log: Any,
        run_tool: Callable[[Any], Awaitable[bool]],
        on_end: Callable[[], None],
        playback: _Playback,
        send_mark: Callable[[str], Awaitable[None]],
    ) -> None:
        self._session = realtime_session
        self._state = state
        self._log = log
        self._run_tool = run_tool
        self._on_end = on_end
        self._playback = playback
        self._send_mark = send_mark
        self._farewell_requested = False
        self._farewell_seen = False
        self._farewell_id: str | None = None
        self._farewell_retried = False
        self._draining = False
        self._hung_up = False
        self._farewell_mark = asyncio.Event()
        self._farewell_flushed = False
        self._farewell_deadline_task: asyncio.Task[None] | None = None
        self._farewell_tasks: list[asyncio.Task[None]] = []
        self._tasks: dict[asyncio.Task[None], str] = {}
        self._outstanding = 0
        # A response is active from the moment we ask for one, not from the
        # provider's ``response.created``: a second tool finishing inside that
        # window must not send a second create.
        self._response_active = False
        # The event_id of our response.create until the provider starts a
        # response (or rejects it), so an error event can be matched to it.
        self._pending_id: str | None = None
        # What each create of ours carried, by event_id, for matching an error
        # to it later (bounded: an accepted create is never heard of again).
        self._sent: dict[str, list[str]] = {}
        self._timers: dict[str, asyncio.Task[None]] = {}
        self._answer_due = False
        self._answered_calls: list[str] = []
        self._user_speaking = False
        self._end_requested = False

    def _start_timer(self, key: str, coro: Awaitable[None]) -> None:
        self._stop_timer(key)
        self._timers[key] = asyncio.create_task(coro, name=key)  # type: ignore[arg-type]

    def _stop_timer(self, key: str) -> None:
        timer = self._timers.pop(key, None)
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    def response_created(self) -> None:
        self._response_active = True
        self._pending_id = None
        self._stop_timer("pending_response")
        if self._farewell_requested:
            self._farewell_seen = True

    async def response_done(self) -> None:
        self._response_active = False
        self._pending_id = None
        self._stop_timer("pending_response")
        await self._settle()

    async def provider_error(self, event_id: str | None = None, code: str | None = None) -> None:
        """A non-fatal provider error.

        Only one that names a ``response.create`` of ours matters: it was
        rejected, so the answer it carried is still owed. Any other error is
        somebody else's. The id is looked up in what we sent, not only in the
        pending create: the other response's ``response.created`` usually arrives
        first, and that is no reason to forget what we asked.
        """
        if event_id is None or event_id not in self._sent:
            return
        self._log.warning("tool_response_rejected", event_id=event_id, code=code)
        if event_id == self._farewell_id:
            await self._farewell_rejected(event_id, code)
            return
        call_ids = self._sent.pop(event_id)
        self._owe(call_ids)
        if self._pending_id == event_id:
            self._pending_id = None
            self._stop_timer("pending_response")
            # "Already has an active response": a real one is running, and its
            # response.done re-settles. Any other rejection: nothing is running.
            if code != ACTIVE_RESPONSE_CODE:
                self._response_active = False
        await self._settle()

    async def _farewell_rejected(self, event_id: str, code: str | None) -> None:
        call_ids = self._sent.pop(event_id)
        self._farewell_id = None
        self._farewell_requested = False
        self._farewell_seen = False
        if self._pending_id == event_id:
            self._pending_id = None
            self._stop_timer("pending_response")
            if code != ACTIVE_RESPONSE_CODE:
                self._response_active = False
        if code == ACTIVE_RESPONSE_CODE and not self._farewell_retried:
            # A response was already running, so there is still a goodbye to say:
            # ask once more when it is done (its response.done re-settles).
            self._farewell_retried = True
            self._owe(call_ids)
            await self._settle()
            return
        # Rejected for some other reason, or twice: no goodbye is coming.
        self._end_requested = False
        self._start_drain("farewell_request_rejected")

    def _owe(self, call_ids: list[str]) -> None:
        """Put an answer we asked for, and that did not happen, back to be asked again."""
        self._answer_due = True
        self._answered_calls = [*call_ids, *self._answered_calls]

    def _clear_pending(self) -> None:
        self._pending_id = None
        self._response_active = False
        self._stop_timer("pending_response")

    async def _pending_expired(self, event_id: str) -> None:
        await asyncio.sleep(PENDING_RESPONSE_TIMEOUT_S)
        if self._pending_id != event_id:
            return
        # Possibly just slow: keep treating the response as active.
        self._log.warning("tool_response_slow", event_id=event_id)
        await asyncio.sleep(PENDING_RESPONSE_HARD_TIMEOUT_S)
        if self._pending_id == event_id:
            self._log.warning("tool_response_never_started", event_id=event_id)
            await self._pending_lost(event_id)

    async def _pending_lost(self, event_id: str) -> None:
        if event_id == self._farewell_id:
            self._clear_pending()
            await self._farewell_rejected(event_id, None)
            return
        self._clear_pending()
        self._owe(self._sent.pop(event_id, []))
        await self._settle()

    async def _speech_hold_expired(self) -> None:
        await asyncio.sleep(SPEECH_HOLD_MAX_S)
        self._log.warning("caller_speech_hold_expired")
        self._user_speaking = False
        await self._settle()

    async def speech_started(self) -> None:
        """The caller began a turn.

        Decision: a tool answer that has not been asked for yet is dropped, not
        held. The caller's turn will be answered by the server's own response
        (server VAD creates one when they stop), and by then the tool outputs
        are in the conversation, so it sees them. Sending ours as well either
        talks over the caller or is rejected as a second active response.
        ``end_call`` is the exception: its answer is the goodbye and the call
        must still end, so it is held until the caller stops.
        """
        self._user_speaking = True
        if self._answer_due and not self._end_requested:
            self._drop_answer("caller_spoke_before_answer")

    async def speech_stopped(self) -> None:
        self._user_speaking = False
        self._stop_timer("speech_hold")
        await self._settle()

    def _drop_answer(self, why: str) -> None:
        self._answer_due = False
        self._log.info("tool_answer_dropped", why=why, tool_call_ids=self._answered_calls)
        self._answered_calls = []

    def start(self, event: Any) -> None:
        """Begin a tool without waiting for it."""
        name = str(getattr(event, "name", "") or "")
        # Counted now, not when the task first runs: a hang-up in between must
        # still find a tool in flight and give it its grace.
        self._outstanding += 1
        self._state.begin_tool(name)
        task = asyncio.create_task(self._run(event), name="tool_call")
        self._tasks[task] = name
        # Whatever way the task ends, including cancelled before it ever ran,
        # the count comes back down exactly once.
        task.add_done_callback(self._release)

    def _release(self, task: asyncio.Task[None]) -> None:
        name = self._tasks.pop(task, None)
        if name is None:
            return
        self._outstanding -= 1
        self._state.end_tool(name)

    async def _run(self, event: Any) -> None:
        call_id = str(getattr(event, "call_id", ""))
        try:
            if await self._run_tool(event):
                self._end_requested = True
            self._answer_due = True
            self._answered_calls.append(call_id)
        except Exception as err:
            # The session turns a failing tool into an output; this is what is
            # left (the output could not be sent). The call carries on, and the
            # model is not asked to answer for a result it was never given.
            log_exception(self._log, "tool_call_task_failed", err, tool_call_id=call_id)
        finally:
            self._release(asyncio.current_task())  # type: ignore[arg-type]
        await self._settle()

    async def _settle(self) -> None:
        try:
            await self._settle_unsafe()
        except Exception as err:
            log_exception(self._log, "tool_settle_failed", err)

    async def _settle_unsafe(self) -> None:
        if self._outstanding or self._response_active:
            return
        if self._user_speaking:
            if self._answer_due and not self._end_requested:
                self._drop_answer("caller_speaking")
            if self._end_requested and "speech_hold" not in self._timers:
                # end_call waits for the caller to stop, but not for ever.
                self._start_timer("speech_hold", self._speech_hold_expired())
            return
        if self._answer_due and self._farewell_requested:
            # The goodbye has been asked for. A tool its response called gets
            # its output sent (that already happened) but no further response:
            # that would be a third one cutting the goodbye off, and the call
            # is ending.
            self._drop_answer("farewell_already_requested")
        if self._answer_due and await self._ask_for_answer():
            return
        if self._end_requested:
            if self._farewell_requested and not self._farewell_seen:
                return  # the goodbye has not started: this was another response's end
            self._end_requested = False
            self._start_drain("farewell_played")

    async def _ask_for_answer(self) -> bool:
        """Send the one ``response.create``. True when the goodbye is now awaited."""
        self._answer_due = False
        call_ids, self._answered_calls = self._answered_calls, []
        self._response_active = True
        event_id = f"tool-answer-{uuid.uuid4().hex}"
        self._pending_id = event_id
        self._sent[event_id] = call_ids
        while len(self._sent) > SENT_CREATES_KEPT:
            del self._sent[next(iter(self._sent))]
        if self._end_requested:
            # Before the await: the provider's response.created can be
            # handled while request_response is still sending.
            self._farewell_requested = True
            self._farewell_seen = False
            self._farewell_id = event_id
        try:
            await self._session.request_response(event_id=event_id)
        except Exception as err:
            self._clear_pending()
            self._sent.pop(event_id, None)
            log_exception(self._log, "tool_response_request_failed", err, tool_call_ids=call_ids)
            if self._farewell_requested and not self._farewell_seen:
                self._farewell_id = None
                # No goodbye is coming: undo, and let the call end below.
                self._farewell_requested = False
        else:
            if (
                self._farewell_requested
                and self._farewell_deadline_task is None
                and not (self._draining or self._hung_up)
            ):
                # Bound the wait for the goodbye: if it never comes, or
                # never finishes playing, the call still ends. (Not if
                # response.created and response.done were both handled
                # while the request was being sent: the drain is running.)
                self._farewell_deadline_task = asyncio.create_task(
                    self._farewell_deadline(), name="farewell_deadline"
                )
                self._farewell_tasks.append(self._farewell_deadline_task)
            if self._pending_id == event_id:
                self._start_timer("pending_response", self._pending_expired(event_id))
            return self._farewell_requested
        return False

    def _start_drain(self, why: str) -> None:
        if self._draining or self._hung_up:
            return
        self._draining = True
        self._farewell_tasks.append(
            asyncio.create_task(self._hang_up_after_farewell(why), name="farewell_drain")
        )

    def mark_received(self, name: str) -> None:
        """The carrier echoed a mark: everything queued before it has played."""
        if name == FAREWELL_MARK:
            self._farewell_mark.set()

    def playback_cleared(self) -> None:
        """A ``clear`` was sent: the carrier dropped what it had queued.

        There is nothing left to wait for, so a drain in progress ends now rather
        than sitting out the fallback tail (a carrier echoes the mark on a clear,
        but the wait must not depend on it).
        """
        if self._draining:
            self._farewell_flushed = True
            self._farewell_mark.set()

    def _hang_up(self, why: str) -> None:
        if self._hung_up:
            return
        self._hung_up = True
        self._log.info("ending_call_after_response_complete", why=why)
        self._on_end()
        self._state.end(TerminationReason.AGENT_ENDED)

    async def _farewell_deadline(self) -> None:
        """Hang up even if the goodbye never finishes: generation or playback stuck."""
        await asyncio.sleep(settings.CALL_FAREWELL_TIMEOUT_S)
        self._log.warning("farewell_timed_out", timeout_s=settings.CALL_FAREWELL_TIMEOUT_S)
        self._hang_up("farewell_timeout")

    async def _hang_up_after_farewell(self, why: str) -> None:
        """Wait for the carrier to play what was queued, then hang up.

        The goodbye response is done, so everything it will say has been sent,
        and the carriers play it at wall-clock speed from the first byte.
        Hanging up at ``response.done`` cuts it off: audio is produced far faster
        than it plays. A mark queued behind the audio is echoed back by the
        carrier when it has played it (both carriers document this, and echo it
        on a clear too); ``_Playback`` is the fallback, and a caller cutting in
        empties it (``interrupt``), which ends the wait at once. The deadline
        task bounds all of it.
        """
        try:
            marked = await self._send_farewell_mark()
            while not (self._farewell_flushed or (marked and self._farewell_mark.is_set())):
                left = self._playback.remaining_s()
                wait = min(left, FAREWELL_POLL_S) if left > 0 else FAREWELL_TAIL_S
                try:
                    await asyncio.wait_for(self._farewell_mark.wait(), timeout=wait)
                except TimeoutError:
                    if left <= 0:
                        break  # the queue is empty and the carrier had its tail
        except asyncio.CancelledError:
            raise
        except Exception as err:
            log_exception(self._log, "farewell_wait_failed", err)
        if (task := self._farewell_deadline_task) is not None:
            task.cancel()  # the drain won: no timeout warning, no second hang-up
        self._hang_up(why)

    async def _send_farewell_mark(self) -> bool:
        try:
            await self._send_mark(FAREWELL_MARK)
        except Exception as err:
            log_exception(self._log, "farewell_mark_failed", err)
            return False
        return True

    async def cancel(self) -> None:
        """Cancel what is still running and wait for it: nothing outlives the call."""
        tasks = [*self._tasks, *self._timers.values(), *self._farewell_tasks]
        self._timers.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _record_tool_call(
    turns: AudioTurnRecorder,
    event: Any,
    result: dict[str, Any],
    *,
    started_at: float,
) -> None:
    """Record a tool invocation so it reaches the ``voice.tool_call`` span.

    Held on the recorder rather than traced immediately: the span tree is built
    once the call ends, and a span emitted mid-call would have no parent.

    The outcome is inferred from the result the tool actually returned. It
    defaults to OK only when there is no evidence of failure, never the reverse —
    inventing failures is how tool-call validity stops being worth reading.
    """
    error = result.get("error")
    outcome = ToolOutcome.ERROR if error else ToolOutcome.OK

    arguments: dict[str, Any] = {}
    raw_arguments = getattr(event, "arguments", None)
    if isinstance(raw_arguments, str):
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(raw_arguments)
            if isinstance(parsed, dict):
                arguments = parsed
    elif isinstance(raw_arguments, dict):
        arguments = raw_arguments

    turns.tool_called(
        str(getattr(event, "name", "") or "unknown"),
        outcome=outcome,
        arguments=arguments,
        duration_ms=(time.monotonic() - started_at) * 1000.0,
        error=str(error) if error else None,
        # When it was called, not when it returned. Without this the span starts
        # at completion and its duration runs off the end of the tool it timed.
        at=started_at,
    )


def _response_was_cancelled(event: Any) -> bool:
    """Whether a ``response.done`` reports a response that was cut short.

    Server-side turn detection cancels the agent's response when the caller
    starts speaking, and reports it here. That is the only reliable signal that a
    turn was interrupted rather than finished — the audio simply stops either
    way, so timing cannot tell them apart.
    """
    response = getattr(event, "response", None)
    return getattr(response, "status", None) == "cancelled"


async def get_agent_workspace_id(agent_id: uuid.UUID, db: AsyncSession) -> uuid.UUID | None:
    """Get workspace ID for an agent."""
    result = await db.execute(
        select(AgentWorkspace.workspace_id).where(AgentWorkspace.agent_id == agent_id).limit(1)
    )
    row = result.scalar_one_or_none()
    return row


async def save_turns_to_call_record(
    call_sid: str,
    recorder: AudioTurnRecorder,
    db: AsyncSession,
    log: Any,
    agent_id: uuid.UUID,
) -> None:
    """Store the recorded turns on the call record.

    Written only when audio actually moved. A call that connected and carried
    nothing leaves the column null, and null is what makes the audio metrics
    report ``not_measurable`` rather than a score of zero.

    Scoped to the agent serving this websocket. The call identifier arrives from
    the connection rather than from anything this process authenticated, so
    without the agent predicate a connection could name any call in the database
    and overwrite its turns.
    """
    if not recorder.has_audio:
        log.info("no_audio_recorded_turns_not_saved")
        return

    result = await db.execute(
        select(CallRecord).where(
            CallRecord.provider_call_id == call_sid,
            CallRecord.agent_id == agent_id,
        )
    )
    call_record = result.scalar_one_or_none()

    if call_record is None:
        log.warning("call_record_not_found_for_turns", call_sid=call_sid)
        return

    call_record.turns = recorder.conversation()
    await db.commit()
    log.info("turns_saved", record_id=str(call_record.id), turns=recorder.turn_count())


async def save_termination_reason(
    call_sid: str,
    termination: TerminationReason,
    db: AsyncSession,
    log: Any,
    agent_id: uuid.UUID,
) -> None:
    """Record why the conversation ended.

    The bridge is the only thing that observes this. Nothing downstream may infer
    it from the call's terminal status — a completed call may have been ended by
    the caller, by the agent, or by a duration cap — so if it is not written here
    it stays null and the run reads as "we do not know", which is true.
    """
    if termination is TerminationReason.UNKNOWN:
        log.info("termination_reason_not_observed")
        return

    result = await db.execute(
        select(CallRecord).where(
            CallRecord.provider_call_id == call_sid,
            CallRecord.agent_id == agent_id,
        )
    )
    call_record = result.scalar_one_or_none()

    if call_record is None:
        log.warning("call_record_not_found_for_termination", call_sid=call_sid)
        return

    call_record.termination_reason = termination.value
    await db.commit()
    log.info("termination_reason_saved", reason=termination.value)


async def _persist_step(
    name: str,
    write: Callable[[AsyncSession], Coroutine[Any, Any, None]],
    db_scope: DbScope,
    log: Any,
) -> None:
    """Run one write on a session of its own, so a failure does not skip the others.

    A write that fails is rolled back (its session is closed) and logged at
    ERROR. It does not fail the call: the call already happened, and the
    failure is the database's, not the conversation's. A fresh session per step
    also means a tool cancelled mid-query cannot leave the connection these
    writes use invalidated.
    """
    try:
        async with db_scope() as db:
            await write(db)
    except Exception:
        log_exception(log, "call_persistence_failed", None, step=name)


async def _persist_call_artifacts(
    *,
    record_key: str,
    agent: Agent,
    realtime_session: GPTRealtimeSession,
    recorder: AudioTurnRecorder | None,
    termination: TerminationReason,
    db_scope: DbScope,
    log: Any,
) -> None:
    """Write what the call produced onto its record.

    The transcript only when the agent stores transcripts; the turn timings
    (when there is a recorder) because they are telemetry about the call rather
    than its content and are what the audio metrics read once the websocket has
    closed; and why the call ended. Each is written independently.
    """
    if not record_key:
        log.warning("no_call_reference_nothing_persisted")
        return

    agent_id = agent.id
    store_transcript = agent.enable_transcript

    if store_transcript:
        transcript = realtime_session.get_transcript()
        await _persist_step(
            "transcript",
            lambda db: save_transcript_to_call_record(
                record_key, transcript, db, log, agent_id=agent_id
            ),
            db_scope,
            log,
        )

    if recorder is not None:
        await _persist_step(
            "turns",
            lambda db: save_turns_to_call_record(record_key, recorder, db, log, agent_id=agent_id),
            db_scope,
            log,
        )
    await _persist_step(
        "termination_reason",
        lambda db: save_termination_reason(record_key, termination, db, log, agent_id=agent_id),
        db_scope,
        log,
    )


async def save_transcript_to_call_record(
    call_sid: str,
    transcript: str,
    db: AsyncSession,
    log: Any,
    agent_id: uuid.UUID,
) -> None:
    """Save transcript to the call record.

    Args:
        call_sid: Provider call ID (CallSid for Twilio, call_control_id for Telnyx)
        transcript: Formatted transcript text
        db: Database session
        log: Logger instance
        agent_id: Restricts the write to this agent's call records. Required,
            not optional: the call identifier comes off the connection rather
            than from anything this process authenticated, so an unscoped write
            lets a connection name any call in the database and overwrite its
            transcript. A default here would have left that door open on every
            call site that forgot to pass it — which is how the Twilio path kept
            the hole after the Telnyx one was closed.
    """
    if not transcript.strip():
        log.debug("empty_transcript_skipped")
        return
    # The session already stops at the cap; this is the same rule at the write,
    # for any caller that hands in its own text.
    transcript = truncate_with_marker(transcript, TRANSCRIPT_MAX_CHARS)

    result = await db.execute(
        select(CallRecord).where(
            CallRecord.provider_call_id == call_sid,
            CallRecord.agent_id == agent_id,
        )
    )
    call_record = result.scalar_one_or_none()

    if call_record:
        call_record.transcript = transcript
        await db.commit()
        log.info("transcript_saved", record_id=str(call_record.id), length=len(transcript))
    else:
        log.warning("call_record_not_found_for_transcript", call_sid=call_sid)


async def _load_agent_for_call(
    db_scope: DbScope, agent_id: str
) -> tuple[Agent | None, uuid.UUID | None]:
    """The agent and its workspace, read on a session that is closed on return.

    The agent comes back detached with its columns loaded, which is all the call
    reads from it; nothing here is lazy-loaded after the session is gone.
    """
    async with db_scope() as db:
        result = await db.execute(select(Agent).where(Agent.id == uuid.UUID(agent_id)))
        agent = result.scalar_one_or_none()
        if agent is None:
            return None, None
        return agent, await get_agent_workspace_id(agent.id, db)


@router.websocket("/twilio/{agent_id}")
async def twilio_media_stream(  # noqa: PLR0912, PLR0915
    websocket: WebSocket,
    agent_id: str,
    db_scope: DbScope = Depends(get_db_scope),
) -> None:
    """WebSocket endpoint for Twilio Media Streams.

    Twilio sends audio via Media Streams in mulaw format at 8kHz.
    This endpoint bridges that audio to our GPT Realtime session.

    Message format from Twilio:
    - {"event": "connected", "protocol": "Call", "version": "1.0.0"}
    - {"event": "start", "start": {"streamSid": "...", "callSid": "..."}}
    - {"event": "media", "media": {"payload": "base64_audio"}}
    - {"event": "stop"}
    """
    session_id = str(uuid.uuid4())
    log = logger.bind(
        endpoint="twilio_media_stream",
        agent_id=agent_id,
        session_id=session_id,
    )

    await websocket.accept()
    log.info("twilio_websocket_connected")

    # Reject new connections during graceful shutdown
    if is_shutting_down():
        log.info("twilio_websocket_rejected_shutdown")
        await websocket.close(code=1012, reason="Server is shutting down")
        return

    # Nothing below runs for a stream that cannot present the token the
    # answering webhook minted: no agent lookup, no realtime session.
    start_frame = await _authorise_twilio_stream(websocket, agent_id, log)
    if start_frame is None:
        return

    stream_sid: str = ""
    call_sid: str = ""
    # The authenticated start frame already names the call, so a setup that
    # fails before the bridge runs can still close this call's row.
    frame_start = start_frame.get("start")
    frame_sid = frame_start.get("callSid") if isinstance(frame_start, dict) else None
    row_key: str = frame_sid if isinstance(frame_sid, str) else ""
    if row_key:
        log = log.bind(call_id=row_key)
    clock = _CallClock()
    clock.start()  # the start frame has been read: that is when the call began
    # Same instant, on the clock the first-audio histogram reads. Taken here,
    # before the model connects, so a slow or retried connect is in the number.
    stream_started_at = time.monotonic()
    call_registered: bool = False
    registration = _CallRegistration()
    call_failed: bool = False
    termination = TerminationReason.UNKNOWN
    slot = SocketSlot()

    try:
        # Load agent configuration
        agent, workspace_id = await _load_agent_for_call(db_scope, agent_id)

        if not agent:
            log.error("agent_not_found")
            await websocket.close(code=4004, reason="Agent not found")
            return

        if not agent.is_active:
            log.error("agent_not_active")
            await websocket.close(code=4003, reason="Agent is not active")
            return

        if not slot.acquire():
            # Past the cap: refuse cleanly. The webhook wrote a ringing row; it
            # is closed failed, never completed, and no model session is opened.
            record_call_refused("twilio", "socket")
            log.warning("call_refused_at_capacity", stage="socket", call_sid=row_key)
            await websocket.close(code=SOCKET_CAPACITY_CLOSE, reason="At capacity")
            await _close_call_record(
                provider="twilio",
                record_key=row_key,
                agent_id=agent_id,
                failed=True,
                duration_seconds=0,
                db_scope=db_scope,
                log=log,
            )
            return

        log.info("agent_loaded", agent_name=agent.name)

        # agent.user_id is now directly the integer user ID
        user_id_int = agent.user_id

        # Build agent config
        agent_config = {
            "system_prompt": agent.system_prompt,
            "enabled_tools": agent.enabled_tools,
            "enabled_tool_ids": agent.enabled_tool_ids,
            "language": agent.language,
            "voice": agent.voice or "shimmer",
            "enable_transcript": agent.enable_transcript,
            "initial_greeting": agent.initial_greeting,
            "pricing_tier": agent.pricing_tier,
        }

        # Callback to register call when it starts
        async def on_call_start(sid: str) -> None:
            nonlocal call_sid, call_registered
            call_sid = sid
            try:
                registered = await registration.start(
                    call_id=sid,
                    agent_id=agent_id,
                    metadata={"provider": "twilio", "session_id": session_id},
                )
                if registered:
                    record_call_initiated(agent_id)
                    call_registered = True
                    log.info("call_registered", call_sid=sid)
                else:
                    log.warning("call_registration_refused", call_sid=sid)
            except Exception:
                log_exception(log, "call_registration_failed", None, call_sid=sid)
            async with db_scope() as db:
                await _bind_call_context(
                    realtime_session,
                    db,
                    provider="twilio",
                    call_id=sid,
                    agent_id=agent.id,
                    log=log,
                )

        # Initialize GPT Realtime session
        conversation_over = False
        try:
            async with GPTRealtimeSession(
                db=None,
                db_scope=db_scope,
                user_id=user_id_int,
                agent_config=agent_config,
                session_id=session_id,
                workspace_id=workspace_id,
                call_id=row_key or None,
            ) as realtime_session:
                # Handle Twilio media stream and capture call_sid
                call_sid, termination = await _handle_twilio_stream(
                    stream_started_at=stream_started_at,
                    websocket=websocket,
                    realtime_session=realtime_session,
                    log=log,
                    enable_transcript=agent.enable_transcript,
                    on_call_start=on_call_start,
                    initial_start=start_frame,
                )
                conversation_over = True
        finally:
            # After the session has closed, because a slow database must not keep
            # a model session open for a caller who has already gone; in a
            # ``finally``, because a close that fails or is cancelled must not
            # lose the call. A conversation that raised has no outcome to save.
            if conversation_over:
                await _persist_call_artifacts(
                    record_key=call_sid,
                    agent=agent,
                    realtime_session=realtime_session,
                    recorder=None,
                    termination=termination,
                    db_scope=db_scope,
                    log=log,
                )

    except WebSocketDisconnect:
        log.info("twilio_websocket_disconnected")
    except RealtimeConnectError as e:
        call_failed = True
        termination = _connect_failure_reason(e)
        await _close_for_unavailable_model(websocket, log, e)
    except Exception as e:
        call_failed = True
        if termination is TerminationReason.UNKNOWN:
            termination = TerminationReason.PIPELINE_ERROR
        log_exception(log, "twilio_websocket_error", e)
    finally:
        slot.release()
        await registration.stop_heartbeat()
        # Unregister call and record metrics
        call_duration = clock.elapsed()
        if not call_registered and await registration.settle():
            # The carrier task was cancelled while registering; the key is there
            # all the same and is this call's to remove.
            record_call_initiated(agent_id)
            call_registered = True
        if call_registered and call_sid:
            try:
                await unregister_call(call_sid)
                if _our_side_failed(call_failed, termination):
                    record_call_failed(
                        agent_id, error_type="websocket_error" if call_failed else "pipeline_error"
                    )
                else:
                    record_call_completed(agent_id, duration_seconds=call_duration)
                log.info(
                    "call_unregistered",
                    call_sid=call_sid,
                    duration_seconds=round(call_duration, 2),
                )
            except Exception:
                log_exception(log, "call_unregistration_failed", None, call_sid=call_sid)
        # After the registry, and independent of it: a Redis that is down must
        # not leave the row ringing.
        # A setup that raised before the bridge ran has no ``call_sid`` of its
        # own, but the start frame named the call, so its row is closed failed
        # rather than left ringing.
        if call_sid or (call_failed and row_key):
            await _close_call_record(
                provider="twilio",
                record_key=call_sid or row_key,
                agent_id=agent_id,
                failed=_our_side_failed(call_failed, termination),
                duration_seconds=call_duration,
                db_scope=db_scope,
                log=log,
                failure_reason=termination if call_failed else None,
            )
        log.info("twilio_websocket_closed", stream_sid=stream_sid, call_sid=call_sid)


async def _bind_call_context(
    realtime_session: GPTRealtimeSession,
    db: AsyncSession,
    *,
    provider: str,
    call_id: str,
    agent_id: uuid.UUID,
    log: Any,
) -> None:
    """Tell the session's tools who is on the line, from the signed webhook's row.

    Failing to find or read it leaves the session without a context, which the
    tools bound to the caller treat as "refuse", so an error here costs the call
    its texts and nothing else.
    """
    try:
        realtime_session.set_call_context(
            await load_call_context(db, provider=provider, call_id=call_id, agent_id=agent_id)
        )
    except Exception:
        log_exception(log, "call_context_load_failed", None)


async def _handle_twilio_stream(  # noqa: PLR0915
    websocket: WebSocket,
    realtime_session: GPTRealtimeSession,
    log: Any,
    enable_transcript: bool = False,
    on_call_start: Any | None = None,
    initial_start: dict[str, Any] | None = None,
    stream_started_at: float | None = None,
) -> tuple[str, TerminationReason]:
    """Handle Twilio Media Stream messages.

    Args:
        websocket: WebSocket connection from Twilio
        realtime_session: GPT Realtime session
        log: Logger instance
        enable_transcript: Whether to capture transcript
        on_call_start: Optional callback when call starts (receives call_sid)
        initial_start: The start frame the endpoint already read off the socket
            in order to authenticate the stream. It is processed here first, so
            the identifiers it carries are not lost by having been consumed.

    Returns:
        The call_sid for transcript saving, and why the call ended.
    """
    stream_sid = ""
    call_sid = ""
    should_end_call = False  # Flag to signal call should end
    state = _BridgeState(stream_started_at=stream_started_at)
    already_read: list[dict[str, Any]] = [initial_start] if initial_start else []

    async def twilio_to_realtime() -> None:
        """Forward audio from Twilio to GPT Realtime."""
        nonlocal stream_sid, call_sid, should_end_call

        try:
            while not should_end_call:
                if already_read:
                    data = already_read.pop(0)
                else:
                    message = await websocket.receive_text()
                    data = json.loads(message)
                event = data.get("event", "")

                if event == "connected":
                    log.info("twilio_stream_connected")

                elif event == "start":
                    start_data = data.get("start", {})
                    stream_sid = start_data.get("streamSid", "")
                    call_sid = start_data.get("callSid", "")
                    state.stream_started()
                    log.info(
                        "twilio_stream_started",
                        stream_sid=stream_sid,
                        call_sid=call_sid,
                    )
                    # Notify that call has started (for registry/metrics)
                    if on_call_start and call_sid:
                        await on_call_start(call_sid)

                elif event == "media":
                    # Decode base64 mulaw audio and forward to Realtime
                    media = data.get("media", {})
                    payload = media.get("payload", "")
                    if payload:
                        audio_bytes = base64.b64decode(payload)
                        await realtime_session.send_audio(audio_bytes)

                elif event == "stop":
                    log.info("twilio_stream_stopped")
                    state.end(TerminationReason.CALLER_HANGUP)
                    break

                elif event == "mark":
                    # Mark events indicate playback position
                    mark_name = data.get("mark", {}).get("name")
                    log.debug("twilio_mark_event", name=mark_name)
                    tools.mark_received(str(mark_name))

        except WebSocketDisconnect as disconnect:
            log.info("twilio_to_realtime_disconnected", close_code=disconnect.code)
            state.end(_carrier_disconnect_reason(disconnect))
        except Exception as e:
            log_exception(log, "twilio_to_realtime_error", e)
            state.end(TerminationReason.PIPELINE_ERROR)

    playback = _Playback()

    def agent_ends_call() -> None:
        nonlocal should_end_call
        should_end_call = True

    async def run_tool(event: Any) -> bool:
        log.info("handling_function_call", tool_call_id=event.call_id, name=event.name)
        result = await realtime_session.execute_function_call(event)
        if result.get("action") == "end_call":
            log.info("end_call_action_received", reason=result.get("reason"))
            return True
        return False

    async def send_farewell_mark(name: str) -> None:
        await websocket.send_text(
            json.dumps({"event": "mark", "streamSid": stream_sid, "mark": {"name": name}})
        )

    tools = _ToolCalls(
        realtime_session=realtime_session,
        state=state,
        log=log,
        run_tool=run_tool,
        on_end=agent_ends_call,
        playback=playback,
        send_mark=send_farewell_mark,
    )

    async def realtime_to_twilio() -> None:  # noqa: PLR0912, PLR0915
        """Forward audio from GPT Realtime to Twilio."""
        conversation_started = False

        try:
            if not realtime_session.connection:
                log.error("no_realtime_connection")
                return

            log.info("realtime_to_twilio_started", waiting_for_events=True)
            event_count = 0
            greeting_triggered = False  # Track if we've triggered the greeting

            async for event in realtime_session.connection:
                event_type = event.type
                conversation_started = conversation_started or _is_conversational(event_type)
                event_count += 1
                if event_type in ACTIVITY_EVENTS:
                    state.touch()

                # Log all events for debugging
                if event_count <= EVENT_LOG_THRESHOLD or event_count % 100 == 0:
                    log.debug("realtime_event_received", event_type=event_type, count=event_count)

                # Trigger initial greeting after session is configured
                # This avoids race condition where audio events arrive before listener is ready
                if event_type == "session.updated" and not greeting_triggered:
                    greeting_triggered = True
                    state.session_ready = True
                    triggered = await realtime_session.trigger_initial_greeting()
                    if triggered:
                        log.info("initial_greeting_triggered_after_session_update")

                elif event_type == "session.created":
                    realtime_session.note_session_created(event)

                elif event_type == "error":
                    if _provider_error_ends_call(
                        event, log, state, realtime_session.openai_session_id
                    ):
                        state.end(TerminationReason.PIPELINE_ERROR)
                        break
                    await tools.provider_error(
                        getattr(getattr(event, "error", None), "event_id", None),
                        getattr(getattr(event, "error", None), "code", None),
                    )

                # Handle audio output
                elif event_type == "response.output_audio.delta":
                    # Get audio delta and send to Twilio
                    # Check various possible attribute names for the audio data
                    delta_data = getattr(event, "delta", None)
                    if not delta_data:
                        # Log event attributes for debugging
                        log.warning(
                            "audio_delta_missing",
                            event_attrs=dir(event),
                            has_delta=hasattr(event, "delta"),
                        )
                        continue
                    if playback.is_cut(getattr(event, "item_id", None)):
                        # In flight when the caller spoke: the carrier was told
                        # to drop this item's audio, so do not send more of it.
                        continue

                    try:
                        audio_bytes = base64.b64decode(delta_data)
                        # Encode for Twilio (already in g711_ulaw format now)
                        payload = base64.b64encode(audio_bytes).decode("utf-8")
                        log.debug(
                            "sending_audio_to_twilio",
                            audio_size=len(audio_bytes),
                            stream_sid=stream_sid,
                        )
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "event": "media",
                                    "streamSid": stream_sid,
                                    "media": {"payload": payload},
                                }
                            )
                        )
                        state.first_audio_sent(
                            "twilio", realtime_session.agent_config.get("pricing_tier")
                        )
                        playback.sent(
                            getattr(event, "item_id", None),
                            getattr(event, "content_index", 0),
                            len(audio_bytes),
                        )
                    except Exception as audio_err:
                        log_exception(log, "audio_send_error", audio_err)

                elif event_type == "input_audio_buffer.speech_started":
                    log.debug("realtime_event", event_type=event_type)
                    await tools.speech_started()
                    if playback.active:
                        # The model cancels its response, but Twilio has buffered
                        # what it was sent and keeps playing it over the caller
                        # until told to drop it.
                        await websocket.send_text(
                            json.dumps({"event": "clear", "streamSid": stream_sid})
                        )
                        log.info("barge_in_cleared_playback", stream_sid=stream_sid)
                        tools.playback_cleared()
                        await _truncate_to_playback(realtime_session, playback, log)

                # Handle tool calls
                elif event_type == "response.function_call_arguments.done":
                    tools.start(event)

                elif event_type == "response.created":
                    tools.response_created()

                # Capture transcript events
                elif (
                    enable_transcript
                    and event_type == "conversation.item.input_audio_transcription.completed"
                ):
                    # User speech transcription
                    if hasattr(event, "transcript") and event.transcript:
                        realtime_session.add_user_transcript(event.transcript)
                        log.debug("user_transcript_captured", length=len(event.transcript))

                elif enable_transcript and event_type == "response.output_audio_transcript.delta":
                    # Assistant speech transcript delta
                    if hasattr(event, "delta") and event.delta:
                        realtime_session.accumulate_assistant_text(event.delta)

                elif enable_transcript and event_type == "response.output_audio_transcript.done":
                    # Assistant speech transcript complete
                    realtime_session.flush_assistant_text()

                # Handle response completion - check if we should end the call
                elif event_type == "response.done":
                    playback.response_done()
                    # Log full response details for debugging
                    response_data = getattr(event, "response", None)
                    if response_data:
                        status = getattr(response_data, "status", "unknown")
                        status_details = getattr(response_data, "status_details", None)
                        output = getattr(response_data, "output", [])
                        output_count = len(output) if output else 0
                        log.info(
                            "response_done_details",
                            status=status,
                            status_details=str(status_details) if status_details else None,
                            output_count=output_count,
                        )
                    else:
                        log.debug("realtime_event", event_type=event_type)
                    await tools.response_done()

                # Log other events
                elif event_type == "input_audio_buffer.speech_stopped":
                    log.debug("realtime_event", event_type=event_type)
                    await tools.speech_stopped()

                elif event_type == "response.output_audio.done":
                    log.debug("realtime_event", event_type=event_type)

        except Exception as e:
            log_exception(log, "realtime_to_twilio_error", e)
            state.end(_receive_failure_reason(e, log, conversation_started=conversation_started))
        finally:
            await tools.cancel()

    # Run both directions until either ends; the other is then ended with it
    # and the carrier socket closed (which is what hangs up a Twilio call).
    termination = await _run_bridge(
        twilio_to_realtime,
        realtime_to_twilio,
        state=state,
        websocket=websocket,
        log=log,
    )
    log.info("twilio_bridge_ended", termination=termination.value)

    return call_sid, termination


@router.websocket("/telnyx/{agent_id}")
async def telnyx_media_stream(  # noqa: PLR0912, PLR0915
    websocket: WebSocket,
    agent_id: str,
    db_scope: DbScope = Depends(get_db_scope),
) -> None:
    """WebSocket endpoint for Telnyx Media Streams.

    Telnyx sends audio via Media Streams in PCMU format at 8kHz.
    This endpoint bridges that audio to our GPT Realtime session.

    Message format from Telnyx:
    - {"event": "start", "stream_id": "...", "call_control_id": "..."}
    - {"event": "media", "media": {"payload": "base64_audio"}}
    - {"event": "stop"}
    """
    session_id = str(uuid.uuid4())
    # The webhook that answered this call put its own identifier for the call in
    # the stream URL. The start frame's call_control_id is not guaranteed to be
    # the same string on a TeXML application, and this is the one the call record
    # was written under.
    webhook_call_id = websocket.query_params.get("call_id", "")
    # Outbound calls reach this same endpoint, so the direction travels with the
    # stream URL. Defaulting to inbound would label every outbound call's trace
    # as inbound, which is worse than a missing attribute.
    direction = (
        Direction.OUTBOUND
        if websocket.query_params.get("direction", "") == Direction.OUTBOUND.value
        else Direction.INBOUND
    )
    log = logger.bind(
        endpoint="telnyx_media_stream",
        agent_id=agent_id,
        session_id=session_id,
        webhook_call_id=webhook_call_id,
        call_id=webhook_call_id or None,
        direction=direction.value,
    )

    # The token rides in the stream URL beside the call identifier it is bound
    # to, so this is decided before the connection is accepted and before the
    # database is touched. Bound to `call_id` as well as the agent: without
    # that, a token for one call could be presented beside another call's
    # identifier to reach that call's row (DECISIONS §33).
    token_result = verify_stream_token(
        websocket.query_params.get("token"),
        provider="telnyx",
        agent_id=agent_id,
        call_id=webhook_call_id,
    )
    if not token_result.ok:
        log.warning("telnyx_stream_token_rejected", reason=token_result.verdict.value)
        await websocket.close(code=STREAM_TOKEN_REJECTED, reason="Stream token rejected")
        return

    # A valid token admits one stream. The first socket to present it claims it;
    # a replay inside its two-minute life is refused, and so is any stream while
    # Redis cannot record the claim (app.core.stream_token_use says why that is
    # the right way round).
    token_claim = await claim_stream_token(websocket.query_params.get("token") or "")
    if not token_claim.ok:
        log.warning("telnyx_stream_token_rejected", reason=token_claim.value)
        await websocket.close(code=STREAM_TOKEN_REJECTED, reason="Stream token rejected")
        return

    await websocket.accept()
    log.info("telnyx_websocket_connected")

    # Reject new connections during graceful shutdown
    if is_shutting_down():
        log.info("telnyx_websocket_rejected_shutdown")
        await websocket.close(code=1012, reason="Server is shutting down")
        return

    stream_id: str = ""
    call_control_id: str = ""
    call_start_time: float = time.time()
    clock = _CallClock()  # started by the stream's start frame
    # The earliest the carrier is known to be there: the socket is accepted.
    # Taken before the agent loads and the model connects, so a slow or retried
    # connect is part of time to first audio (the start frame follows at once).
    stream_started_at = time.monotonic()
    call_registered: bool = False
    registration = _CallRegistration()
    call_failed: bool = False
    slot = SocketSlot()
    recorder = AudioTurnRecorder()
    # The recorder times on the monotonic clock and the trace is anchored to the
    # wall clock; both start here, so turn offsets and span timestamps line up
    # instead of being shifted by however long the first speech took to arrive.
    recorder.mark_call_start(time.monotonic())
    # Stays UNKNOWN unless the bridge sees something that says why the call
    # ended. Guessing here would put an invented reason into the trace that a
    # dashboard would then group and count.
    termination = TerminationReason.UNKNOWN

    try:
        # Load agent configuration
        agent, workspace_id = await _load_agent_for_call(db_scope, agent_id)

        if not agent:
            log.error("agent_not_found")
            await websocket.close(code=4004, reason="Agent not found")
            return

        if not agent.is_active:
            log.error("agent_not_active")
            await websocket.close(code=4003, reason="Agent is not active")
            return

        if not slot.acquire():
            # Past the cap: refuse cleanly. The webhook wrote a ringing row; it
            # is closed failed, never completed, and no model session is opened.
            record_call_refused("telnyx", "socket")
            log.warning("call_refused_at_capacity", stage="socket", call_control_id=webhook_call_id)
            await websocket.close(code=SOCKET_CAPACITY_CLOSE, reason="At capacity")
            await _close_call_record(
                provider="telnyx",
                record_key=webhook_call_id,
                agent_id=agent_id,
                failed=True,
                duration_seconds=0,
                db_scope=db_scope,
                log=log,
            )
            return

        log.info("agent_loaded", agent_name=agent.name)

        # An agent with transcripts switched off has had its owner decline to
        # store what was said. That covers the metrics and the trace too, so the
        # recorder keeps the timings and drops the words.
        recorder.retain_text = agent.enable_transcript

        # agent.user_id is now directly the integer user ID
        user_id_int = agent.user_id

        # Build agent config
        agent_config = {
            "system_prompt": agent.system_prompt,
            "enabled_tools": agent.enabled_tools,
            "enabled_tool_ids": agent.enabled_tool_ids,
            "language": agent.language,
            "voice": agent.voice or "shimmer",
            "enable_transcript": agent.enable_transcript,
            "initial_greeting": agent.initial_greeting,
            "pricing_tier": agent.pricing_tier,
        }

        # Callback to register call when it starts
        async def on_call_start(cid: str) -> None:
            nonlocal call_control_id, call_registered
            call_control_id = cid
            try:
                registered = await registration.start(
                    call_id=cid,
                    agent_id=agent_id,
                    metadata={"provider": "telnyx", "session_id": session_id},
                )
                if registered:
                    record_call_initiated(agent_id)
                    call_registered = True
                    log.info("call_registered", call_control_id=cid)
                else:
                    log.warning("call_registration_refused", call_control_id=cid)
            except Exception:
                log_exception(log, "call_registration_failed", None, call_control_id=cid)
            async with db_scope() as db:
                await _bind_call_context(
                    realtime_session,
                    db,
                    provider="telnyx",
                    call_id=webhook_call_id or cid,
                    agent_id=agent.id,
                    log=log,
                )

        # Initialize GPT Realtime session
        conversation_over = False
        try:
            async with GPTRealtimeSession(
                db=None,
                db_scope=db_scope,
                user_id=user_id_int,
                agent_config=agent_config,
                session_id=session_id,
                workspace_id=workspace_id,
                call_id=webhook_call_id or None,
            ) as realtime_session:
                # Handle Telnyx media stream and capture call_control_id
                call_control_id, termination = await _handle_telnyx_stream(
                    stream_started_at=stream_started_at,
                    websocket=websocket,
                    realtime_session=realtime_session,
                    log=log,
                    enable_transcript=agent.enable_transcript,
                    on_call_start=on_call_start,
                    recorder=recorder,
                    clock=clock,
                )
                conversation_over = True
        finally:
            # After the session has closed, because a slow database must not keep
            # a model session open for a caller who has already gone; in a
            # ``finally``, because a close that fails or is cancelled must not
            # lose the call. A conversation that raised has no outcome to save.
            if conversation_over:
                await _persist_call_artifacts(
                    record_key=webhook_call_id or call_control_id,
                    agent=agent,
                    realtime_session=realtime_session,
                    recorder=recorder,
                    termination=termination,
                    db_scope=db_scope,
                    log=log,
                )

    except WebSocketDisconnect:
        log.info("telnyx_websocket_disconnected")
    except RealtimeConnectError as e:
        call_failed = True
        termination = _connect_failure_reason(e)
        await _close_for_unavailable_model(websocket, log, e)
    except Exception as e:
        call_failed = True
        if termination is TerminationReason.UNKNOWN:
            termination = TerminationReason.PIPELINE_ERROR
        log_exception(log, "telnyx_websocket_error", e)
    finally:
        slot.release()
        await registration.stop_heartbeat()
        # Unregister call and record metrics
        call_duration = clock.elapsed()
        if not call_registered and await registration.settle():
            # The carrier task was cancelled while registering; the key is there
            # all the same and is this call's to remove.
            record_call_initiated(agent_id)
            call_registered = True
        if call_registered and call_control_id:
            try:
                await unregister_call(call_control_id)
                if _our_side_failed(call_failed, termination):
                    record_call_failed(
                        agent_id, error_type="websocket_error" if call_failed else "pipeline_error"
                    )
                else:
                    record_call_completed(agent_id, duration_seconds=call_duration)
                log.info(
                    "call_unregistered",
                    call_control_id=call_control_id,
                    duration_seconds=round(call_duration, 2),
                )
            except Exception:
                log_exception(
                    log, "call_unregistration_failed", None, call_control_id=call_control_id
                )

        # After the registry, and independent of it: a Redis that is down must
        # not leave the row ringing. Only for a stream that announced itself or
        # carried audio: a socket that opened and said nothing is not a call.
        # Or one whose setup raised: the token binds the stream to the webhook's
        # call id, so that row is this stream's to close, failed, even though no
        # start frame was ever handled (the Realtime connect failing, say).
        if call_control_id or recorder.has_audio or (call_failed and webhook_call_id):
            await _close_call_record(
                provider="telnyx",
                record_key=webhook_call_id or call_control_id,
                agent_id=agent_id,
                failed=_our_side_failed(call_failed, termination),
                duration_seconds=call_duration,
                db_scope=db_scope,
                log=log,
                failure_reason=termination if call_failed else None,
            )

        # Only for a call that actually carried something: a stream that
        # announced itself, audio that moved, or a failure worth recording. A
        # connection rejected for an unknown agent, or one that opened and said
        # nothing, returns through this same `finally`, and a completed
        # voice.call span for it would put calls that never happened into every
        # dashboard that counts them.
        if call_failed or call_registered or recorder.has_audio:
            _emit_call_trace(
                provider="telnyx",
                call_id=webhook_call_id or call_control_id or session_id,
                provider_call_id=call_control_id or webhook_call_id,
                agent_id=agent_id,
                recorder=recorder,
                call_start_time=call_start_time,
                # The span is anchored at handler entry, like the turn offsets,
                # so it runs to the end of the handler; the billed duration on
                # the row and the metrics is from the start frame.
                call_duration_s=max(0.0, time.time() - call_start_time),
                failed=_our_side_failed(call_failed, termination),
                termination=termination,
                direction=direction,
            )
        log.info("telnyx_websocket_closed", stream_id=stream_id, call_control_id=call_control_id)


async def _handle_telnyx_stream(  # noqa: PLR0915
    websocket: WebSocket,
    realtime_session: GPTRealtimeSession,
    log: Any,
    enable_transcript: bool = False,
    on_call_start: Any | None = None,
    recorder: AudioTurnRecorder | None = None,
    clock: _CallClock | None = None,
    stream_started_at: float | None = None,
) -> tuple[str, TerminationReason]:
    """Handle Telnyx Media Stream messages.

    Args:
        websocket: WebSocket connection from Telnyx
        realtime_session: GPT Realtime session
        log: Logger instance
        enable_transcript: Whether to capture transcript
        on_call_start: Optional callback when call starts (receives call_control_id)
        recorder: Collects the turn timings the audio metrics are computed from

    Returns:
        The call_control_id for transcript saving, and why the conversation
        ended — UNKNOWN unless the bridge saw evidence of a reason.
    """
    turns = recorder if recorder is not None else AudioTurnRecorder()
    stream_id = ""
    call_control_id = ""
    should_end_call = False  # Flag to signal call should end
    state = _BridgeState(stream_started_at=stream_started_at)

    async def telnyx_to_realtime() -> None:
        """Forward audio from Telnyx to GPT Realtime."""
        nonlocal stream_id, call_control_id, should_end_call

        try:
            while not should_end_call:
                message = await websocket.receive_text()
                data = json.loads(message)
                event = data.get("event", "")

                if event == "start":
                    if clock is not None:
                        clock.start()
                    state.stream_started()
                    stream_id = data.get("stream_id", "")
                    start_data = data.get("start", {})
                    call_control_id = start_data.get("call_control_id", "")
                    log.info(
                        "telnyx_stream_started",
                        stream_id=stream_id,
                        call_control_id=call_control_id,
                    )
                    # Notify that call has started (for registry/metrics)
                    if on_call_start and call_control_id:
                        await on_call_start(call_control_id)

                elif event == "media":
                    # Decode base64 PCMU audio and forward to Realtime
                    media = data.get("media", {})
                    payload = media.get("payload", "")
                    if payload:
                        audio_bytes = base64.b64decode(payload)
                        await realtime_session.send_audio(audio_bytes)

                elif event == "stop":
                    log.info("telnyx_stream_stopped")
                    # The carrier tore the stream down. On an inbound call that
                    # is the caller hanging up; the agent ending the call takes
                    # the other branch and overwrites this.
                    state.end(TerminationReason.CALLER_HANGUP)
                    break

                elif event == "mark":
                    mark_name = data.get("mark", {}).get("name")
                    log.debug("telnyx_mark_event", name=mark_name)
                    tools.mark_received(str(mark_name))

        except WebSocketDisconnect as disconnect:
            log.info("telnyx_to_realtime_disconnected", close_code=disconnect.code)
            state.end(_carrier_disconnect_reason(disconnect))
        except Exception as e:
            log_exception(log, "telnyx_to_realtime_error", e)
            state.end(TerminationReason.PIPELINE_ERROR)

    playback = _Playback()

    def agent_ends_call() -> None:
        nonlocal should_end_call
        should_end_call = True

    async def run_tool(event: Any) -> bool:
        return await _run_tool_call(event, realtime_session=realtime_session, turns=turns, log=log)

    async def send_farewell_mark(name: str) -> None:
        await websocket.send_text(json.dumps({"event": "mark", "mark": {"name": name}}))

    tools = _ToolCalls(
        realtime_session=realtime_session,
        state=state,
        log=log,
        run_tool=run_tool,
        on_end=agent_ends_call,
        playback=playback,
        send_mark=send_farewell_mark,
    )

    async def realtime_to_telnyx() -> None:  # noqa: PLR0912, PLR0915
        """Forward audio from GPT Realtime to Telnyx."""
        conversation_started = False

        try:
            if not realtime_session.connection:
                log.error("no_realtime_connection")
                state.end(TerminationReason.PIPELINE_ERROR)
                return

            greeting_triggered = False  # Track if we've triggered the greeting

            async for event in realtime_session.connection:
                event_type = event.type
                conversation_started = conversation_started or _is_conversational(event_type)
                if event_type in ACTIVITY_EVENTS:
                    state.touch()

                # Trigger initial greeting after session is configured
                # This avoids race condition where audio events arrive before listener is ready
                if event_type == "session.updated" and not greeting_triggered:
                    greeting_triggered = True
                    state.session_ready = True
                    triggered = await realtime_session.trigger_initial_greeting()
                    if triggered:
                        log.info("initial_greeting_triggered_after_session_update")

                elif event_type == "session.created":
                    realtime_session.note_session_created(event)

                elif event_type == "error":
                    if _provider_error_ends_call(
                        event, log, state, realtime_session.openai_session_id
                    ):
                        state.end(TerminationReason.PIPELINE_ERROR)
                        break
                    await tools.provider_error(
                        getattr(getattr(event, "error", None), "event_id", None),
                        getattr(getattr(event, "error", None), "code", None),
                    )

                # Handle audio output
                elif event_type == "response.output_audio.delta":
                    if playback.is_cut(getattr(event, "item_id", None)):
                        continue
                    if hasattr(event, "delta") and event.delta:
                        audio_bytes = base64.b64decode(event.delta)
                        payload = base64.b64encode(audio_bytes).decode("utf-8")
                        turns.agent_audio_delta(byte_count=len(audio_bytes))
                        await websocket.send_text(
                            json.dumps(
                                {
                                    "event": "media",
                                    "stream_id": stream_id,
                                    "media": {"payload": payload},
                                }
                            )
                        )
                        state.first_audio_sent(
                            "telnyx", realtime_session.agent_config.get("pricing_tier")
                        )
                        playback.sent(
                            getattr(event, "item_id", None),
                            getattr(event, "content_index", 0),
                            len(audio_bytes),
                        )

                # Handle tool calls: started here, finished beside this loop
                elif event_type == "response.function_call_arguments.done":
                    tools.start(event)

                elif event_type == "response.created":
                    tools.response_created()

                # Capture transcript events. The recorder is fed regardless of
                # whether transcripts are stored: it needs the text to attribute
                # turns, and the agent's own words are the only ground truth
                # there is for what it meant to say.
                elif _record_transcript_event(
                    event,
                    event_type,
                    turns=turns,
                    realtime_session=realtime_session,
                    enable_transcript=enable_transcript,
                ):
                    pass

                # Handle response completion - check if we should end the call
                elif event_type == "response.done":
                    playback.response_done()
                    log.debug("realtime_event", event_type=event_type)
                    turns.agent_turn_ended(interrupted=_response_was_cancelled(event))
                    await tools.response_done()

                elif event_type == "input_audio_buffer.speech_started":
                    log.debug("realtime_event", event_type=event_type)
                    await tools.speech_started()
                    # Order matters: ask before recording, because recording the
                    # caller's turn closes the agent's.
                    talked_over = turns.agent_is_speaking
                    turns.caller_speech_started()
                    if talked_over or playback.active:
                        # Server VAD cancels the response upstream, but Telnyx has
                        # already buffered whatever audio was sent and will keep
                        # playing it over the caller unless the buffer is flushed.
                        # This is the difference between an agent that stops when
                        # interrupted and one that talks through it.
                        await websocket.send_text(json.dumps({"event": "clear"}))
                        log.info("barge_in_cleared_playback")
                        tools.playback_cleared()
                    await _truncate_to_playback(realtime_session, playback, log)

                elif event_type == "input_audio_buffer.speech_stopped":
                    log.debug("realtime_event", event_type=event_type)
                    turns.caller_speech_stopped()
                    await tools.speech_stopped()

                elif event_type == "response.output_audio.done":
                    log.debug("realtime_event", event_type=event_type)

        except Exception as e:
            log_exception(log, "realtime_to_telnyx_error", e)
            state.end(_receive_failure_reason(e, log, conversation_started=conversation_started))
        finally:
            await tools.cancel()

    # Run both directions until either ends; the other is then ended with it
    # and the carrier socket closed with 1000, which is the code Telnyx does not
    # answer by reconnecting.
    termination = await _run_bridge(
        telnyx_to_realtime,
        realtime_to_telnyx,
        state=state,
        websocket=websocket,
        log=log,
    )
    log.info("telnyx_bridge_ended", termination=termination.value)

    return call_control_id, termination
