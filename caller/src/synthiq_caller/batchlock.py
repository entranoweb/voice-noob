"""One process at a time in a batch directory.

Two ``batch`` or ``batch --resume`` processes in one directory would each place the calls the
other is placing, and race on run numbers. The first takes an exclusive ``flock`` on the
directory itself and keeps it until it exits; the kernel frees it if the process dies. The
second is refused at once, before it reads or dials anything.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


class BatchDirectoryBusy(ValueError):
    """Another process is running a batch in this directory."""


@contextmanager
def hold(directory: str | Path) -> Iterator[None]:
    """Hold the batch directory for the ``with`` block; raise ``BatchDirectoryBusy`` if taken."""
    root = Path(directory)
    created = not root.exists()
    root.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise BatchDirectoryBusy(
                f"another batch is running in {root}; a batch directory takes one process at a "
                "time. No call was placed"
            ) from error
        yield
    finally:
        os.close(descriptor)  # closing the descriptor drops the lock
        if created:
            with contextlib.suppress(OSError):  # not empty: the batch wrote something
                root.rmdir()  # one that stopped before writing anything leaves no directory
