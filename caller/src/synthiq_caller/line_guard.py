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
import math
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

    def release(self, *, ended: bool = True) -> None:
        """Free the line. ``ended=False``: the call may still be live, so record no end."""
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        try:
            _write(descriptor, self._started, time.time() if ended else 0.0)
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
            os.close(descriptor)


def _open_directory(directory: Path) -> int:
    """Open the lock directory (made 0700 if absent) and vet the descriptor, not the path.

    The checks run on the open descriptor and the lock file is opened relative to it,
    so the directory cannot be swapped between the check and the open.
    """
    if not directory.is_absolute():
        raise LineBusy(
            f"lock directory {directory} is not an absolute path; "
            "give --line-lock-dir (or $SYNTHIQ_CALLER_LOCK_DIR, $XDG_STATE_HOME) in full"
        )
    if not directory.is_symlink():
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as error:
        raise LineBusy(
            f"lock directory {directory} is a symbolic link or not a directory "
            f"({error.strerror}); refusing to use it"
        ) from error
    try:
        info = os.fstat(descriptor)
        if info.st_uid != os.geteuid():
            raise LineBusy(f"lock directory {directory} is not owned by the current user")
        if info.st_mode & 0o022:
            raise LineBusy(
                f"lock directory {directory} is group- or world-writable; "
                "chmod go-w it or choose another with --line-lock-dir"
            )
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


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
        directory_fd = _open_directory(self.lock_dir)
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC
        created = False
        try:
            try:
                descriptor = os.open(
                    self._path(number).name,
                    flags | os.O_CREAT | os.O_EXCL,
                    0o600,
                    dir_fd=directory_fd,
                )
                created = True
            except FileExistsError:
                descriptor = os.open(self._path(number).name, flags, dir_fd=directory_fd)
        except OSError as error:
            raise LineBusy(
                f"lock file for {number} is a symbolic link or cannot be opened ({error.strerror})"
            ) from error
        finally:
            os.close(directory_fd)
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
        started, ended = _read(descriptor, fresh=created)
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
                    f"longest call + {self.min_gap_s:g}s gap, {free_at - now:.0f}s from now). "
                    f"Only if you have confirmed that no caller process is running and the carrier "
                    f"shows no live call to {number}, delete the lock file; deleting it while "
                    f"another call holds it breaks the one-call-per-line rule"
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


def _read(descriptor: int, *, fresh: bool = False) -> tuple[float, float]:
    """(started, ended) of the last call; ended is below started when no end was recorded.

    A lock file that exists but is empty or unreadable (a crash mid-write, a stray edit)
    is not "never called": it counts as a call with no recorded end, started at the
    file's modification time. Only a file this process just created is fresh.
    """
    if fresh:
        return 0.0, 0.0
    os.lseek(descriptor, 0, os.SEEK_SET)
    parts = os.read(descriptor, 128).decode("ascii", "replace").split()
    try:
        if len(parts) != 2:
            raise ValueError("expected two timestamps")
        started, ended = float(parts[0]), float(parts[1])
        if not (math.isfinite(started) and math.isfinite(ended)) or started <= 0:
            raise ValueError("not a timestamp")
    except ValueError:
        return max(os.fstat(descriptor).st_mtime, 1.0), 0.0
    return started, ended


def _write(descriptor: int, started: float, ended: float) -> None:
    """Overwrite the record in place with one fixed-width write, then fsync.

    The file is never truncated, so there is no moment at which it is empty. It is
    not replaced by a new file either: the lock is held on this inode, and a
    replacement would let a second process lock a different one.
    """
    record = f"{started:017.3f} {ended:017.3f}\n".encode("ascii")
    os.pwrite(descriptor, record, 0)
    os.fsync(descriptor)


def planned_calls(scenarios: Sequence[Any], chains: Sequence[Any], repeats: int) -> int:
    """The calls a batch will place: one per scenario, and one per step of each chain."""
    per_round = len(scenarios) + sum(len(chain.calls) for _, chain in chains)
    return repeats * per_round


def remaining_calls(units: Sequence[Mapping[str, Any]], chains: Sequence[Any]) -> int:
    """The calls a resumed batch will place: one per run unit, one per step of each chain unit."""
    steps = {file: len(chain.calls) for file, chain in chains}
    return sum(steps.get(u.get("file"), 1) if u.get("kind") == "chain" else 1 for u in units)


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
    if not where.is_absolute():
        raise SystemExit(f"lock directory {where} is not an absolute path; no call was placed")
    return LineGuard(where, args.min_gap)


def check_durations(
    scenarios: Sequence[tuple[str, float]], *, answer_wait_s: float, max_call_s: float
) -> None:
    """Refuse a scenario whose ``max_seconds`` could outlast the bound the guard relies on.

    The carrier is told to end every call at ``max_call_s`` (``TimeLimit``), and the
    crash wait assumes it. A scenario allowed longer than that would be cut off, and
    one allowed much longer would make the wait wrong. Raises ``SystemExit`` before
    anything is dialled.
    """
    for name, max_seconds in scenarios:
        if max_seconds + answer_wait_s > max_call_s:
            raise SystemExit(
                f"{name}: max_seconds {max_seconds:g} plus {answer_wait_s:g}s to answer is more "
                f"than the {max_call_s:g}s a call to a real line may last; lower max_seconds. "
                "No call was placed"
            )
