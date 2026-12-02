"""Deploy drain: stop taking calls, let the live ones finish.

A deploy sends SIGTERM. Without this, uvicorn closes every media socket at once
and each call on the box ends mid-sentence. With it (``DrainingUvicornWorker``,
``app/core/drain_worker.py``) the worker first:

* flips ``is_draining()``: the answering webhooks refuse new calls with a spoken
  message and hang up, ``/health/ready`` answers 503, the campaign worker and
  ``POST /calls`` stop starting calls;
* keeps serving the media sockets of calls the carrier already answered (their
  stream tokens were minted before the drain), and waits for the worker's live
  phone calls to reach zero, up to ``CALL_DRAIN_TIMEOUT_S``;
* only then lets uvicorn begin its normal shutdown, which closes whatever is
  left (counted in ``synthiq_drain_calls_cut_total``).

"Live calls" are the carrier media sockets this worker holds
(``call_admission.live_sockets``): exact and in-process. Browser widget sessions
(``/embed``, ``/realtime``) are not counted and end with the shutdown.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

from app.monitoring.metrics import record_calls_cut_by_drain, record_drain_state

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
from app.services import call_admission

_draining = False


def _log() -> structlog.stdlib.BoundLogger:
    return structlog.get_logger()  # type: ignore[no-any-return]


def is_draining() -> bool:
    """True from SIGTERM until the process exits."""
    return _draining


def begin_drain() -> None:
    global _draining
    _draining = True


def reset_for_tests() -> None:
    global _draining
    _draining = False


@dataclass(frozen=True)
class DrainResult:
    drained: bool  # every live call ended on its own
    cut: int  # live calls left when the time ran out (or the drain was skipped)
    elapsed_s: float
    skipped: bool = False  # an operator signalled again: stop waiting


async def run_drain(
    timeout_s: float,
    *,
    skip: asyncio.Event | None = None,
    live_calls: Callable[[], int] = call_admission.live_sockets,
    poll_s: float = 1.0,
    log_every_s: float = 10.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> DrainResult:
    """Flag the drain, then wait until no call is live, the cap, or ``skip``."""
    begin_drain()
    started = clock()
    live = live_calls()
    _log().warning("drain_started", active_calls=live, timeout_s=timeout_s)
    record_drain_state(draining=True, active_calls=live)
    last_logged = started
    skipped = False

    while live > 0:
        now = clock()
        if now - started >= timeout_s:
            break
        if skip is not None and skip.is_set():
            skipped = True
            break
        if now - last_logged >= log_every_s:
            last_logged = now
            _log().info(
                "drain_waiting",
                active_calls=live,
                remaining_s=round(timeout_s - (now - started), 1),
            )
        await sleep(poll_s)
        live = live_calls()
        record_drain_state(draining=True, active_calls=live)

    elapsed = clock() - started
    if live == 0:
        _log().info("drain_complete", elapsed_s=round(elapsed, 1))
        return DrainResult(drained=True, cut=0, elapsed_s=elapsed)

    record_calls_cut_by_drain(live)
    _log().error(
        "drain_calls_cut",
        active_calls=live,
        elapsed_s=round(elapsed, 1),
        reason="skipped" if skipped else "timeout",
    )
    return DrainResult(drained=False, cut=live, elapsed_s=elapsed, skipped=skipped)
