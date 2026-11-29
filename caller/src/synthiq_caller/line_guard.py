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
import stat
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

LOCK_DIR_ENV = "SYNTHIQ_CALLER_LOCK_DIR"
DEFAULT_MIN_GAP_S = 20.0
# The most calls one batch may place to a real line unless the operator says more.
DEFAULT_MAX_CALLS = 20
MAX_REPEATS = 10
# Longer than any scenario's max_seconds in use (default 120); a bound, not a limit enforced here.
DEFAULT_MAX_CALL_S = 600.0


class LineBusy(RuntimeError):
    """Another call to this number is in progress, here or in another process."""


def default_lock_dir(env: Mapping[str, str]) -> Path:
    if env.get(LOCK_DIR_ENV):
        return Path(env[LOCK_DIR_ENV])
    state = env.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "synthiq-caller" / "line-locks"


class LineHold:
    """The lock on one line. ``release`` records when the call ended."""

    def __init__(self, descriptor: int, started: float) -> None:
        self._descriptor: int | None = descriptor
        self._started = started

    def release(self) -> None:
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        try:
            _write(descriptor, self._started, time.time())
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _check_directory(directory: Path) -> None:
    """Make the directory if needed (0700) and refuse one this user cannot trust."""
    if not directory.is_symlink():
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = directory.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise LineBusy(f"lock directory {directory} is a symbolic link; refusing to use it")
    if not stat.S_ISDIR(info.st_mode):
        raise LineBusy(f"lock directory {directory} is not a directory")
    if info.st_uid != os.geteuid():
        raise LineBusy(f"lock directory {directory} is not owned by the current user")
    if info.st_mode & 0o022:
        raise LineBusy(
            f"lock directory {directory} is group- or world-writable; "
            "chmod go-w it or choose another with --line-lock-dir"
        )


@dataclass(frozen=True)
class LineGuard:
    lock_dir: Path
    min_gap_s: float = DEFAULT_MIN_GAP_S
    # The longest a call can last, once answered. A call whose end was never recorded
    # (the process died) may still be live at the carrier until this has passed.
    max_call_s: float = DEFAULT_MAX_CALL_S

    def _path(self, number: str) -> Path:
        # Numbers reaching here are strict E.164; this keeps the name safe regardless.
        return self.lock_dir / f"line-{re.sub(r'[^0-9]', '', number)}.lock"

    async def acquire(self, number: str, answer_wait_s: float = 0.0) -> LineHold:
        """Lock ``number`` and wait out the gap since its last call. Raises ``LineBusy``.

        ``answer_wait_s`` is how long the leg waits for the call to be answered.
        """
        _check_directory(self.lock_dir)
        try:
            descriptor = os.open(
                self._path(number), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
            )
        except OSError as error:
            raise LineBusy(
                f"lock file for {number} is a symbolic link or cannot be opened ({error.strerror})"
            ) from error
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise LineBusy(f"lock file for {number} is not a regular file")
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            os.close(descriptor)
            raise LineBusy(
                f"{number} is being called by another call on this machine; "
                "never two calls to one line at once"
            ) from error
        except BaseException:
            os.close(descriptor)
            raise
        started, ended = _read(descriptor)
        now = time.time()
        if started and ended < started:
            # No end was recorded: the earlier process died mid-call, and its hang-up
            # may never have reached the carrier.
            free_at = started + answer_wait_s + self.max_call_s + self.min_gap_s
            if now < free_at:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
                os.close(descriptor)
                raise LineBusy(
                    f"an earlier call to {number} (started {started:.0f}) never recorded an end, "
                    "so it may still be live; not before "
                    f"{free_at:.0f} (start + {answer_wait_s:g}s to answer + {self.max_call_s:g}s "
                    f"longest call + {self.min_gap_s:g}s gap, {free_at - now:.0f}s from now), "
                    f"or delete the lock file once the line is known to be quiet"
                )
            wait = 0.0
        else:
            wait = self.min_gap_s - (now - ended)
        hold = LineHold(descriptor, now)
        try:
            if wait > 0:
                await asyncio.sleep(min(wait, self.min_gap_s))
            # Written now, with no end: a call that dies is known to have started.
            hold._started = time.time()  # noqa: SLF001
            _write(descriptor, hold._started, 0.0)  # noqa: SLF001
        except BaseException:
            hold.release()
            raise
        return hold


def _read(descriptor: int) -> tuple[float, float]:
    """(started, ended) of the last call; ended is below started when no end was recorded."""
    os.lseek(descriptor, 0, os.SEEK_SET)
    parts = os.read(descriptor, 128).decode("ascii", "replace").split()
    try:
        started = float(parts[0]) if parts else 0.0
        ended = float(parts[1]) if len(parts) > 1 else 0.0
    except ValueError:
        return 0.0, 0.0
    return started, ended


def _write(descriptor: int, started: float, ended: float) -> None:
    os.lseek(descriptor, 0, os.SEEK_SET)
    os.ftruncate(descriptor, 0)
    os.write(descriptor, f"{started:.3f} {ended:.3f}\n".encode("ascii"))


def planned_calls(scenarios: Sequence[Any], chains: Sequence[Any], repeats: int) -> int:
    """The calls a batch will place: one per scenario, and one per step of each chain."""
    per_round = len(scenarios) + sum(len(chain.calls) for _, chain in chains)
    return repeats * per_round


def check_call_cap(planned: int, repeats: int, *, max_calls: int, allow_many: bool) -> None:
    """Refuse a batch of more calls to a real line than the defaults, unless overridden.

    Any cap above the default needs ``--allow-many-calls``: ``--max-calls`` alone
    only lowers it. Raises ``SystemExit``; nothing has been dialled when this runs.
    """
    if allow_many:
        return
    if max_calls > DEFAULT_MAX_CALLS:
        raise SystemExit(
            f"--max-calls {max_calls} is above the default of {DEFAULT_MAX_CALLS}; "
            "that also needs --allow-many-calls. No call was placed"
        )
    if repeats > MAX_REPEATS:
        raise SystemExit(
            f"--repeats {repeats} is more than {MAX_REPEATS} calls of each scenario to a real "
            "line; pass --allow-many-calls if you mean it. No call was placed"
        )
    if planned > max_calls:
        raise SystemExit(
            f"{planned} calls are planned (a chain counts one per step) and --max-calls is "
            f"{max_calls}; pass --allow-many-calls if you mean it. No call was placed"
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
