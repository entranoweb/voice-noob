"""Who is on the line, decided by the server and never by the model.

A voice agent's tools act on behalf of the person who is talking to it. That
person's identity must come from what the carrier told us, not from tool
arguments the model fills in from the caller's speech (a caller can say "text
this number" or "cancel appointment 41" and a model will oblige).

``CallContext`` is that identity for one call. It is built once, on the server,
from the ``CallRecord`` that the signed carrier webhook wrote, and handed to the
``ToolRegistry``, which passes it to every tool that needs it. A channel that has
no carrier call (the browser test page, the embed widget, the dashboard tool
runner, QA) has no context, and a tool that needs one refuses.

This is the shared plumbing for tools bound to the caller: the SMS tools use it
now; the CRM tools (list, cancel and reschedule only for the contact matching
``caller_number``) take the same object.
"""

import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.call_record import CallDirection, CallRecord

logger = structlog.get_logger()

# E.164: "+", a non-zero digit, at most 15 digits in all. Anything else the
# carrier sent (a withheld caller ID such as "anonymous", a short code, an
# extension) is not a number a message can be sent to, so it is not kept.
_E164 = re.compile(r"^\+[1-9]\d{6,14}$")


def normalise_phone(value: str | None) -> str | None:
    """The number as ``+digits``, or None when it is not a plain E.164 number.

    Spaces, dashes, dots and brackets are formatting and are dropped. A number
    without a leading ``+`` is not guessed at: which country it belongs to is
    exactly what the server cannot know.
    """
    if not value:
        return None
    cleaned = re.sub(r"[\s().-]", "", value)
    return cleaned if _E164.match(cleaned) else None


def same_phone(a: str | None, b: str | None) -> bool:
    """True when both are valid numbers and equal after normalising."""
    left, right = normalise_phone(a), normalise_phone(b)
    return left is not None and left == right


@dataclass
class CallContext:
    """The verified facts about one carrier call, plus its per-call tool budget.

    Attributes:
        provider: ``twilio`` or ``telnyx``.
        call_id: The carrier's id for the call (the key of its CallRecord).
        direction: ``inbound`` or ``outbound``.
        caller_number: The remote party's number in E.164: the caller on an
            inbound call, the person dialled on an outbound one. None when the
            carrier gave no usable number (withheld caller ID).
        workspace_id: The workspace the call belongs to.
    """

    provider: str
    call_id: str
    direction: str
    caller_number: str | None
    workspace_id: uuid.UUID | None = None
    # The call record this call writes to, and when it started: where its tool
    # executions are stored and what their offsets count from.
    call_record_id: uuid.UUID | None = None
    call_started_at: datetime | None = None
    _sms_sent: int = field(default=0, init=False, repr=False)

    @property
    def sms_sent(self) -> int:
        return self._sms_sent

    def reserve_sms(self, limit: int) -> bool:
        """Take one of the call's text-message slots. False when none is left.

        There is no ``await`` between the check and the increment, so two tool
        calls in flight at once cannot both take the last slot. A send that the
        provider does not accept gives its slot back with ``release_sms``.
        """
        if self._sms_sent >= limit:
            return False
        self._sms_sent += 1
        return True

    def release_sms(self) -> None:
        self._sms_sent = max(0, self._sms_sent - 1)


async def load_call_context(
    db: AsyncSession,
    *,
    provider: str,
    call_id: str,
    agent_id: uuid.UUID,
) -> CallContext | None:
    """Build the context for a call from the row its signed webhook wrote.

    Looked up by the carrier, the carrier call id AND the agent, as the other per-call
    lookups in ``telephony_ws`` are, so a stream cannot be given another
    agent's call. None when there is no such row; the caller then runs with no
    context and the tools that need one refuse.
    """
    result = await db.execute(
        select(CallRecord).where(
            CallRecord.provider == provider,
            CallRecord.provider_call_id == call_id,
            CallRecord.agent_id == agent_id,
        )
    )
    record = result.scalar_one_or_none()
    if record is None:
        logger.warning("call_context_no_record", provider=provider)
        return None
    remote = (
        record.to_number if record.direction == CallDirection.OUTBOUND.value else record.from_number
    )
    caller_number = normalise_phone(remote)
    if caller_number is None:
        logger.info("call_context_no_usable_number", provider=provider)
    return CallContext(
        provider=provider,
        call_id=call_id,
        direction=record.direction,
        caller_number=caller_number,
        workspace_id=record.workspace_id,
        call_record_id=record.id,
        call_started_at=record.started_at,
    )
