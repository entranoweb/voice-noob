"""Run a realtime session's tools beside its event loop, and sequence the answer.

For the loops that forward events to a browser (the dashboard and the embed
sockets). A tool can take 15 s; run inline it stops the loop that reads the
model's events, so the caller's speech events, the audio and the provider's
errors all queue behind a CRM request, and several calls in one response run one
after the other.

Here each call is a task and the loop keeps reading. The phone bridge
(``_ToolCalls`` in ``telephony_ws``) subclasses this and adds ending the call;
the sequencing is shared. Realtime holds one active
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
        self._tasks: dict[asyncio.Task[None], str] = {}
        self._outstanding = 0
        # Active from the moment we ask, not from ``response.created``.
        self._response_active = False
        self._pending_id: str | None = None
        self._sent: dict[str, list[str]] = {}
        self._pending_timer: asyncio.Task[None] | None = None
        self._answer_due = False
        self._answered_calls: list[str] = []
        self._user_speaking = False
        # Calls whose arguments are done but whose response has not ended yet,
        # by call_id; and every call_id ever started, so no call runs twice.
        self._held: dict[str, Any] = {}
        self._started_calls: set[str] = set()

    async def handle(self, event: Any) -> None:
        """Take what a server event means for tools and answers; ignore the rest."""
        event_type = getattr(event, "type", None)
        if event_type == "response.function_call_arguments.done":
            self.hold(event)
        elif event_type == "response.created":
            self.response_created()
        elif event_type == "response.done":
            await self.response_done(event)
        elif event_type == "input_audio_buffer.speech_started":
            await self.speech_started()
        elif event_type == "input_audio_buffer.speech_stopped":
            await self.speech_stopped()
        elif event_type == "error":
            error = getattr(event, "error", None)
            await self.provider_error(
                getattr(error, "event_id", None), getattr(error, "code", None)
            )

    def hold(self, event: Any) -> None:
        """Take a finished-arguments event; the tool runs only if its response completes.

        ``response.function_call_arguments.done`` "also [is] emitted when a
        Response is interrupted, incomplete, or cancelled" (OpenAI server-events
        reference), so a caller's barge-in can produce one for a call the model
        never finished deciding on. The call is held by ``call_id`` and released
        by the ``response.done`` of ``event.response_id`` (``response_done``).

        An event with no ``response_id`` cannot be tied to a response. The SDK
        types it as required (``ResponseFunctionCallArgumentsDoneEvent``), so
        this is not expected from the provider; it is logged and run as before.
        """
        call_id = str(getattr(event, "call_id", "") or "")
        if call_id and (call_id in self._held or call_id in self._started_calls):
            return  # the same call twice: it runs once
        if not getattr(event, "response_id", None):
            self._log.warning("tool_call_without_response_id", tool_call_id=call_id)
            self.start(event)
            return
        self._held[call_id] = event

    def _release_held(self, response_event: Any) -> None:
        """Run the held calls of a finished response if it completed; drop them if not."""
        response = getattr(response_event, "response", None)
        if response is None or not self._held:
            return
        response_id = getattr(response, "id", None)
        output = list(getattr(response, "output", None) or [])
        item_status = {
            str(getattr(item, "call_id", "")): getattr(item, "status", None)
            for item in output
            if getattr(item, "call_id", None)
        }
        status = getattr(response, "status", None)
        for call_id, held in list(self._held.items()):
            if response_id is not None:
                mine = getattr(held, "response_id", None) == response_id
            else:
                mine = call_id in item_status
            if not mine:
                continue
            del self._held[call_id]
            item = item_status.get(call_id)
            if status == "completed" and item in (None, "completed"):
                self._started_calls.add(call_id)
                self.start(held)
                continue
            reason = status if status != "completed" else f"item_{item}"
            details = getattr(response, "status_details", None)
            self._log.warning(
                "tool_call_dropped_incomplete_response",
                tool_call_id=call_id,
                name=str(getattr(held, "name", "") or ""),
                reason=reason,
                detail=str(getattr(details, "reason", None) or ""),
            )

    def _drop_held(self, why: str) -> None:
        """Teardown: nothing held is ever run, and nothing is left behind."""
        held, self._held = self._held, {}
        for call_id, event in held.items():
            self._log.warning(
                "tool_call_dropped_incomplete_response",
                tool_call_id=call_id,
                name=str(getattr(event, "name", "") or ""),
                reason=why,
                detail="",
            )

    def start(self, event: Any) -> None:
        """Begin a tool without waiting for it."""
        name = str(getattr(event, "name", "") or "")
        # Counted now, not when the task first runs: a hang-up in between must
        # still find a tool in flight.
        self._outstanding += 1
        self._on_tool_started(name)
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
        self._on_tool_released(name)

    async def _execute(self, event: Any) -> None:
        """Run one tool and send its output. A subclass may wrap or record it."""
        self._log.info(
            "handling_function_call",
            tool_call_id=str(getattr(event, "call_id", "")),
            name=event.name,
        )
        await self._session.execute_function_call(event)

    async def _run(self, event: Any) -> None:
        call_id = str(getattr(event, "call_id", ""))
        try:
            await self._execute(event)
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
        self._on_response_created()

    async def response_done(self, event: Any = None) -> None:
        # Released first: a tool counted as outstanding keeps the settle below
        # from asking for an answer before it has finished.
        self._release_held(event)
        self._response_active = False
        self._pending_id = None
        self._stop_timer()
        await self._settle()

    async def provider_error(self, event_id: str | None = None, code: str | None = None) -> None:
        """A provider error; only one naming a ``response.create`` of ours matters."""
        if event_id is None or event_id not in self._sent:
            return
        self._log.warning("tool_response_rejected", event_id=event_id, code=code)
        if await self._rejected_create(event_id, code):
            return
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
        if self._answer_due and not self._answer_survives_speech():
            self._drop_answer("caller_spoke_before_answer")

    async def speech_stopped(self) -> None:
        self._user_speaking = False
        self._on_speech_stopped()
        await self._settle()

    def _drop_answer(self, why: str) -> None:
        self._answer_due = False
        self._log.info("tool_answer_dropped", why=why, tool_call_ids=self._answered_calls)
        self._answered_calls = []

    def _owe(self, call_ids: list[str]) -> None:
        self._answer_due = True
        self._answered_calls = [*call_ids, *self._answered_calls]

    def _clear_pending(self) -> None:
        self._pending_id = None
        self._response_active = False
        self._stop_timer()

    def _stop_timer(self) -> None:
        timer, self._pending_timer = self._pending_timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def _settle(self) -> None:
        try:
            await self._settle_unsafe()
        except Exception as err:
            log_exception(self._log, "tool_settle_failed", err)

    async def _settle_unsafe(self) -> None:
        if self._outstanding or self._response_active:
            return
        if self._user_speaking:
            if self._answer_due and not self._answer_survives_speech():
                self._drop_answer("caller_speaking")
            self._on_settled_while_speaking()
            return
        self._before_ask()
        if self._answer_due and await self._ask_for_answer():
            return
        self._on_settled()

    # Hooks. Nothing here does anything: a session with more to sequence than
    # an answer (the phone bridge's goodbye and hang-up) overrides them.

    def _pending_timeouts(self) -> tuple[float, float]:
        """Seconds before a create that has not started is warned about, then lost."""
        return PENDING_RESPONSE_TIMEOUT_S, PENDING_RESPONSE_HARD_TIMEOUT_S

    def _on_tool_started(self, name: str) -> None:
        """A tool was counted as outstanding."""

    def _on_tool_released(self, name: str) -> None:
        """A tool is no longer outstanding."""

    def _on_response_created(self) -> None:
        """The provider started a response."""

    def _on_speech_stopped(self) -> None:
        """The caller's turn ended (before settling)."""

    def _answer_survives_speech(self) -> bool:
        """Whether an answer not yet asked for is kept when the caller speaks."""
        return False

    def _on_settled_while_speaking(self) -> None:
        """Settling found the caller speaking and nothing outstanding."""

    def _before_ask(self) -> None:
        """Settling found nothing outstanding or active and the caller silent."""

    def _on_settled(self) -> None:
        """Settling ended with no ``response.create`` sent."""

    async def _rejected_create(self, event_id: str, code: str | None) -> bool:  # noqa: ARG002
        """Handle a rejected create specially; True when it has been dealt with."""
        return False

    def _before_create(self, event_id: str) -> None:
        """A ``response.create`` is about to be sent (before the await)."""

    def _on_create_failed(self) -> None:
        """Sending the create raised; the pending state is already cleared."""

    def _on_create_sent(self) -> bool:
        """The create was sent. True when what it asks for is still awaited."""
        return False

    async def _ask_for_answer(self) -> bool:
        self._answer_due = False
        call_ids, self._answered_calls = self._answered_calls, []
        self._response_active = True
        event_id = f"tool-answer-{uuid.uuid4().hex}"
        self._pending_id = event_id
        self._sent[event_id] = call_ids
        while len(self._sent) > SENT_CREATES_KEPT:
            del self._sent[next(iter(self._sent))]
        self._before_create(event_id)
        try:
            await self._session.request_response(event_id=event_id)
        except Exception as err:
            self._clear_pending()
            self._sent.pop(event_id, None)
            log_exception(self._log, "tool_response_request_failed", err, tool_call_ids=call_ids)
            self._on_create_failed()
        else:
            awaited = self._on_create_sent()
            if self._pending_id == event_id:
                self._stop_timer()
                self._pending_timer = asyncio.create_task(
                    self._pending_expired(event_id), name="pending_response"
                )
            return awaited
        return False

    async def _pending_expired(self, event_id: str) -> None:
        warn_s, lost_s = self._pending_timeouts()
        await asyncio.sleep(warn_s)
        if self._pending_id != event_id:
            return
        self._log.warning("tool_response_slow", event_id=event_id)
        await asyncio.sleep(lost_s)
        if self._pending_id == event_id:
            self._log.warning("tool_response_never_started", event_id=event_id)
            await self._pending_lost(event_id)

    async def _pending_lost(self, event_id: str) -> None:
        self._clear_pending()
        self._owe(self._sent.pop(event_id, []))
        await self._settle()

    async def cancel(self) -> None:
        """Cancel what is still running and wait for it: nothing outlives the session."""
        await self._cancel_tasks([])

    async def _cancel_tasks(self, extra: list[asyncio.Task[None]]) -> None:
        self._drop_held("session_closed")
        tasks = [*self._tasks, *extra]
        if self._pending_timer is not None:
            tasks.append(self._pending_timer)
            self._pending_timer = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
