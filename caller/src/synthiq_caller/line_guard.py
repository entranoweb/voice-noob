"""Never two calls to one line at once, and a pause between calls to the same line.

A real number rings in a real place. Two sessions on one machine (or two
batches in one) must not ring it together, and a loop must not ring it back to
back. Each destination number has a lock file in a directory shared by every
process on the machine; the lock is an exclusive ``flock``, so it is released
by the kernel if the process dies. The file also holds the time of the last
call, which is where the minimum gap is measured from.

The directory is ``--line-lock-dir``, else ``$SYNTHIQ_CALLER_LOCK_DIR``, else
``$XDG_STATE_HOME/synthiq-caller/line-locks`` (``~/.local/state/...``). It is
not inside a run directory: two runs with different ``--out`` must still meet
at the same lock.

A line that is busy is refused at once, not queued: the operator decides
whether to wait. A line that was called recently is waited for, with the lock
held, so nobody else slips in during the wait.
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

LOCK_DIR_ENV = "SYNTHIQ_CALLER_LOCK_DIR"
DEFAULT_MIN_GAP_S = 20.0
# The most calls one batch may place to a real line unless the operator says more.
DEFAULT_MAX_CALLS = 20
MAX_REPEATS = 10


class LineBusy(RuntimeError):
    """Another call to this number is in progress, here or in another process."""


def default_lock_dir(env: Mapping[str, str]) -> Path:
    if env.get(LOCK_DIR_ENV):
        return Path(env[LOCK_DIR_ENV])
    state = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "synthiq-caller" / "line-locks"


class LineHold:
    """The lock on one line. ``release`` records when the call ended."""

    def __init__(self, descriptor: int) -> None:
        self._descriptor: int | None = descriptor

    def release(self) -> None:
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        try:
            _write_time(descriptor, time.time())
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


@dataclass(frozen=True)
class LineGuard:
    lock_dir: Path
    min_gap_s: float = DEFAULT_MIN_GAP_S

    def _path(self, number: str) -> Path:
        # Numbers reaching here are strict E.164; this keeps the name safe regardless.
        return self.lock_dir / f"line-{re.sub(r'[^0-9]', '', number)}.lock"

    async def acquire(self, number: str) -> LineHold:
        """Lock ``number`` and wait out the gap since its last call. Raises ``LineBusy``."""
        self.lock_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self._path(number), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(descriptor)
            raise LineBusy(
                f"{number} is being called by another call on this machine; "
                "never two calls to one line at once"
            ) from error
        hold = LineHold(descriptor)
        try:
            wait = self.min_gap_s - (time.time() - _read_time(descriptor))
            if wait > 0:
                await asyncio.sleep(min(wait, self.min_gap_s))
            # Written now, not only at release: a crashed call still counts as a call.
            _write_time(descriptor, time.time())
        except BaseException:
            hold.release()
            raise
        return hold


def _read_time(descriptor: int) -> float:
    os.lseek(descriptor, 0, os.SEEK_SET)
    try:
        return float(os.read(descriptor, 64).decode("ascii", "replace").strip() or 0.0)
    except ValueError:
        return 0.0


def _write_time(descriptor: int, when: float) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.ftruncate(descriptor, 0)
    os.write(descriptor, f"{when:.3f}\n".encode("ascii"))


def check_call_cap(planned: int, repeats: int, *, max_calls: int, allow_many: bool) -> None:
    """Refuse a batch of more calls to a real line than the operator has allowed for.

    Raises ``SystemExit``; nothing has been dialled when this runs.
    """
    if allow_many:
        return
    if repeats > MAX_REPEATS:
        raise SystemExit(
            f"--repeats {repeats} is more than {MAX_REPEATS} calls of each scenario to a real "
            "line; pass --allow-many-calls if you mean it. No call was placed"
        )
    if planned > max_calls:
        raise SystemExit(
            f"{planned} calls are planned and --max-calls is {max_calls}; pass --max-calls "
            "higher with --allow-many-calls if you mean it. No call was placed"
        )


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """The flags every command that places a real call takes."""
    parser.add_argument(
        "--line-lock-dir",
        default="",
        help="where the per-number lock files live, shared by every process on this machine "
        f"(default: ${LOCK_DIR_ENV}, else $XDG_STATE_HOME/synthiq-caller/line-locks)",
    )
    parser.add_argument(
        "--min-gap",
        type=float,
        default=DEFAULT_MIN_GAP_S,
        help="least seconds between the end of one call to a number and the start of the next "
        f"(default {DEFAULT_MIN_GAP_S:g})",
    )


def from_arguments(args: argparse.Namespace, env: Mapping[str, str]) -> LineGuard:
    if args.min_gap < 0:
        raise SystemExit(f"--min-gap {args.min_gap} is negative; no call was placed")
    where = Path(args.line_lock_dir) if args.line_lock_dir else default_lock_dir(env)
    return LineGuard(where, args.min_gap)
