"""Run a realtime session's tools beside its event loop, and sequence the answer.

For the loops that forward events to a browser (the dashboard and the embed
sockets). A tool can take 15 s; run inline it stops the loop that reads the
model's events, so the caller's speech events, the audio and the provider's
errors all queue behind a CRM request, and several calls in one response run one
after the other.

Here each call is a task and the loop keeps reading. The sequencing is the phone
bridge's (``_ToolCalls`` in ``telephony_ws``): Realtime holds one active
response, so the model is asked to speak (one ``response.create``, tagged with an
``event_id``) only when no tool is outstanding and no response is active; the
outputs themselves go out as each tool finishes; a create the provider rejects
is owed again; a create that never starts a response is asked for again; and an
answer that has not been asked for when the caller starts speaking is dropped,
because the server's own response to that turn will see the outputs.

Not here: ending the call. A browser session has no carrier to hang up, and an
``end_call`` result was never acted on in these loops; the model's answer to it
is simply spoken.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import TYPE_CHECKING, Any

from app.core.log_redaction import log_exception

if TYPE_CHECKING:
    from app.services.gpt_realtime import GPTRealtimeSession

# A create the provider neither starts (response.created) nor rejects within
# this long is only warned about: it may be accepted and merely late, and a
# second create would make the model give the tool result twice. Only after the
# hard bound as well is it treated as lost and asked for again.
PENDING_RESPONSE_TIMEOUT_S = 5.0
PENDING_RESPONSE_HARD_TIMEOUT_S = 10.0
SENT_CREATES_KEPT = 8
ACTIVE_RESPONSE_CODE = "conversation_already_has_active_response"


class ToolAnswers:
    """Tool tasks for one realtime session and the one answer that follows them."""

    def __init__(self, *, realtime_session: GPTRealtimeSession, log: Any) -> None:
        self._session = realtime_session
        self._log = log
        self._tasks: set[asyncio.Task[None]] = set()
        self._outstanding = 0
        # Active from the moment we ask, not from ``response.created``.
        self._response_active = False
        self._pending_id: str | None = None
        self._sent: dict[str, list[str]] = {}
        self._pending_timer: asyncio.Task[None] | None = None
        self._answer_due = False
        self._answered_calls: list[str] = []
        self._user_speaking = False

    async def handle(self, event: Any) -> None:
        """Take what a server event means for tools and answers; ignore the rest."""
        event_type = getattr(event, "type", None)
        if event_type == "response.function_call_arguments.done":
            self.start(event)
        elif event_type == "response.created":
            self.response_created()
        elif event_type == "response.done":
            await self.response_done()
        elif event_type == "input_audio_buffer.speech_started":
            await self.speech_started()
        elif event_type == "input_audio_buffer.speech_stopped":
            await self.speech_stopped()
        elif event_type == "error":
            error = getattr(event, "error", None)
            await self.provider_error(
                getattr(error, "event_id", None), getattr(error, "code", None)
            )

    def start(self, event: Any) -> None:
        """Begin a tool without waiting for it."""
        self._outstanding += 1
        task = asyncio.create_task(self._run(event), name="tool_call")
        self._tasks.add(task)
        task.add_done_callback(self._release)

    def _release(self, task: asyncio.Task[None]) -> None:
        if task in self._tasks:
            self._tasks.discard(task)
            self._outstanding -= 1

    async def _run(self, event: Any) -> None:
        call_id = str(getattr(event, "call_id", ""))
        self._log.info("handling_function_call", tool_call_id=call_id, name=event.name)
        try:
            await self._session.execute_function_call(event)
            self._answer_due = True
            self._answered_calls.append(call_id)
        except Exception as err:
            # The session turns a failing tool into an output; this is what is
            # left (the output could not be sent): the model is not asked to
            # answer for a result it was never given.
            log_exception(self._log, "tool_call_task_failed", err, tool_call_id=call_id)
        finally:
            self._release(asyncio.current_task())  # type: ignore[arg-type]
        await self._settle()

    def response_created(self) -> None:
        self._response_active = True
        self._pending_id = None
        self._stop_timer()

    async def response_done(self) -> None:
        self._response_active = False
        self._pending_id = None
        self._stop_timer()
        await self._settle()

    async def provider_error(self, event_id: str | None = None, code: str | None = None) -> None:
        """A provider error; only one naming a ``response.create`` of ours matters."""
        if event_id is None or event_id not in self._sent:
            return
        self._log.warning("tool_response_rejected", event_id=event_id, code=code)
        self._owe(self._sent.pop(event_id))
        if self._pending_id == event_id:
            self._pending_id = None
            self._stop_timer()
            # "Already has an active response": a real one is running and its
            # response.done re-settles. Any other rejection: nothing is running.
            if code != ACTIVE_RESPONSE_CODE:
                self._response_active = False
        await self._settle()

    async def speech_started(self) -> None:
        """The caller began a turn: an answer not yet asked for is dropped.

        The server's own response to their turn will see the tool outputs;
        sending ours as well talks over them or is rejected.
        """
        self._user_speaking = True
        if self._answer_due:
            self._drop_answer("caller_spoke_before_answer")

    async def speech_stopped(self) -> None:
        self._user_speaking = False
        await self._settle()

    def _drop_answer(self, why: str) -> None:
        self._answer_due = False
        self._log.info("tool_answer_dropped", why=why, tool_call_ids=self._answered_calls)
        self._answered_calls = []

    def _owe(self, call_ids: list[str]) -> None:
        self._answer_due = True
        self._answered_calls = [*call_ids, *self._answered_calls]

    def _stop_timer(self) -> None:
        timer, self._pending_timer = self._pending_timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def _settle(self) -> None:
        try:
            if self._outstanding or self._response_active:
                return
            if self._user_speaking:
                if self._answer_due:
                    self._drop_answer("caller_speaking")
                return
            if self._answer_due:
                await self._ask_for_answer()
        except Exception as err:
            log_exception(self._log, "tool_settle_failed", err)

    async def _ask_for_answer(self) -> None:
        self._answer_due = False
        call_ids, self._answered_calls = self._answered_calls, []
        self._response_active = True
        event_id = f"tool-answer-{uuid.uuid4().hex}"
        self._pending_id = event_id
        self._sent[event_id] = call_ids
        while len(self._sent) > SENT_CREATES_KEPT:
            del self._sent[next(iter(self._sent))]
        try:
            await self._session.request_response(event_id=event_id)
        except Exception as err:
            self._pending_id = None
            self._response_active = False
            self._stop_timer()
            self._sent.pop(event_id, None)
            log_exception(self._log, "tool_response_request_failed", err, tool_call_ids=call_ids)
        else:
            if self._pending_id == event_id:
                self._stop_timer()
                self._pending_timer = asyncio.create_task(
                    self._pending_expired(event_id), name="pending_response"
                )

    async def _pending_expired(self, event_id: str) -> None:
        await asyncio.sleep(PENDING_RESPONSE_TIMEOUT_S)
        if self._pending_id != event_id:
            return
        self._log.warning("tool_response_slow", event_id=event_id)
        await asyncio.sleep(PENDING_RESPONSE_HARD_TIMEOUT_S)
        if self._pending_id == event_id:
            self._log.warning("tool_response_never_started", event_id=event_id)
            self._pending_id = None
            self._response_active = False
            self._pending_timer = None
            self._owe(self._sent.pop(event_id, []))
            await self._settle()

    async def cancel(self) -> None:
        """Cancel what is still running and wait for it: nothing outlives the session."""
        tasks = [*self._tasks]
        if self._pending_timer is not None:
            tasks.append(self._pending_timer)
            self._pending_timer = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
