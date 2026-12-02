"""Admission control: how many live calls a worker will carry.

Two checks, because the webhook and the media socket of one call can land on
different gunicorn workers and neither can see the other's memory.

* **Webhook** (cheapest for the caller: a spoken message, no row, no stream).
  Counts live calls in the call registry, which every worker writes to, and
  compares with ``MAX_ACTIVE_CALLS_PER_WORKER x workers``. The registry entry is
  written when the stream's start frame arrives, so calls still between webhook
  and start frame are not counted; a burst can overshoot by roughly that many.
  A registry that is off or unreachable counts zero, so the webhook check then
  admits (the registry logs the failure).
* **Socket** (exact, in-process). Counts bridges running in this worker and
  closes the one past the cap. It is the backstop for the burst above.

Each live call's registry entry is heartbeated by its bridge, and expires
``CALL_REGISTRY_TTL`` (90 s) after the last beat, so after a crash the webhook
check is conservative for at most that long; the in-process count dies
with its worker and cannot leak.
"""

from __future__ import annotations

import asyncio
import os

import structlog

from app.core.config import settings
from app.services.call_registry import get_call_count


# Resolved at call time, not cached at import: the app config caches bound loggers on first
# use, which would hide these events from structlog.testing.capture_logs in a full run.
def _log() -> structlog.stdlib.BoundLogger:
    return structlog.get_logger()  # type: ignore[no-any-return]


BUSY_MESSAGE = "All our lines are busy, please call back shortly."

# TwiML and TeXML share this shape: say it, then hang up. No <Connect><Stream>.
BUSY_DOCUMENT = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>{BUSY_MESSAGE}</Say>
    <Hangup/>
</Response>"""

# What a caller hears when the worker is draining for a deploy. A 200 with a
# document the carrier executes, like the busy one: the carrier says the words
# and hangs up. A 5xx would be read by the carrier as a failed webhook, with
# whatever its fallback does (an error announcement, or nothing), which this
# repository cannot test.
DRAIN_MESSAGE = "We are unable to take your call right now. Please call back in a few minutes."
DRAIN_DOCUMENT = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>{DRAIN_MESSAGE}</Say>
    <Hangup/>
</Response>"""

# Close code for a socket refused at the cap: RFC 6455 "try again later".
SOCKET_CAPACITY_CLOSE = 1013

_live_sockets = 0


def cap() -> int:
    """The per-worker cap, 0 when disabled (zero or negative)."""
    return max(0, settings.MAX_ACTIVE_CALLS_PER_WORKER)


def worker_count() -> int:
    """Worker processes the cap multiplies by.

    ``GUNICORN_WORKERS``, else ``WEB_CONCURRENCY`` (gunicorn's ``post_fork`` hook
    sets it to the number it resolved, default included). Neither set means a
    bare ``uvicorn``: one worker. A value that is not a whole number of at least
    1 is an operator error: it is logged as one and counts as 1.
    """
    for name in ("GUNICORN_WORKERS", "WEB_CONCURRENCY"):
        raw = os.environ.get(name, "").strip()
        if not raw:
            continue
        if raw.isdigit() and int(raw) >= 1:
            return int(raw)
        _log().error("call_admission_bad_worker_count", variable=name, value=raw, assumed=1)
        return 1
    return 1


def log_startup() -> None:
    """Say at boot what the cap works out to, and warn when it is guessing."""
    if cap() == 0:
        _log().info("call_admission_disabled")
        return
    if not (
        os.environ.get("GUNICORN_WORKERS", "").strip()
        or os.environ.get("WEB_CONCURRENCY", "").strip()
    ):
        _log().warning(
            "call_admission_assumes_one_worker",
            per_worker=cap(),
            hint="set GUNICORN_WORKERS or WEB_CONCURRENCY if more than one worker runs",
        )
    _log().info("call_admission_enabled", per_worker=cap(), workers=worker_count())


async def webhook_at_capacity() -> bool:
    """True when the registry shows every worker's share of calls in use.

    A count that takes longer than ``CALL_ADMISSION_COUNT_TIMEOUT_S`` admits the
    call: the caller is better served by a stream than by a stalled answer.
    """
    if cap() == 0:
        return False
    try:
        count = await asyncio.wait_for(
            get_call_count(), timeout=settings.CALL_ADMISSION_COUNT_TIMEOUT_S
        )
    except TimeoutError:
        _log().warning(
            "call_admission_count_timeout",
            timeout_s=settings.CALL_ADMISSION_COUNT_TIMEOUT_S,
            admitted=True,
        )
        return False
    return count >= cap() * worker_count()


class SocketSlot:
    """One bridge's place in this worker's live-call count.

    ``release`` is idempotent and meant for a ``finally``: the slot cannot be
    kept by an error path because the count is only ever changed here.
    """

    def __init__(self) -> None:
        self._held = False

    def acquire(self) -> bool:
        global _live_sockets
        if cap() and _live_sockets >= cap():
            return False
        _live_sockets += 1
        self._held = True
        return True

    def release(self) -> None:
        global _live_sockets
        if self._held:
            self._held = False
            _live_sockets -= 1


def live_sockets() -> int:
    return _live_sockets
