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

Entries of a crashed worker linger until ``CALL_REGISTRY_TTL``, so after a crash
the webhook check is conservative for up to that long; the in-process count dies
with its worker and cannot leak.
"""

from __future__ import annotations

import multiprocessing
import os

from app.core.config import settings
from app.services.call_registry import get_call_count

BUSY_MESSAGE = "All our lines are busy, please call back shortly."

# TwiML and TeXML share this shape: say it, then hang up. No <Connect><Stream>.
BUSY_DOCUMENT = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>{BUSY_MESSAGE}</Say>
    <Hangup/>
</Response>"""

# Close code for a socket refused at the cap: RFC 6455 "try again later".
SOCKET_CAPACITY_CLOSE = 1013

_live_sockets = 0


def cap() -> int:
    """The per-worker cap, 0 when disabled (zero or negative)."""
    return max(0, settings.MAX_ACTIVE_CALLS_PER_WORKER)


def worker_count() -> int:
    """Gunicorn's worker count, resolved the way ``gunicorn.conf.py`` does."""
    raw = os.environ.get("GUNICORN_WORKERS", "").strip()
    if raw.isdigit() and int(raw) >= 1:
        return int(raw)
    return min(multiprocessing.cpu_count() * 2 + 1, 8)


async def webhook_at_capacity() -> bool:
    """True when the registry shows every worker's share of calls in use."""
    if cap() == 0:
        return False
    return await get_call_count() >= cap() * worker_count()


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
