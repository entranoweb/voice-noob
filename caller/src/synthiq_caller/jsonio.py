"""Writing run files so that a person can read them.

``json.dumps`` escapes every character outside ASCII by default, so an agent's
"I'm sorry" with a typographic apostrophe was saved as ``I\\u2019m sorry``.
That is valid JSON, and unreadable in the file and in anything that greps it.
Run files are UTF-8 text with the characters the agent actually used.
"""

from __future__ import annotations

import errno
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any


def to_text(payload: Any) -> str:
    return json.dumps(payload, indent=1, ensure_ascii=False)


def _fsync_directory(directory: Path) -> None:
    """Make a rename in ``directory`` survive a power cut. A platform that cannot open a
    directory (Windows) skips this: its rename is already journalled."""
    try:
        descriptor = os.open(directory, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


def _umask() -> int:
    current = os.umask(0)
    os.umask(current)
    return current


def write_text_atomic(path: Path, text: str, *, replace: bool = True) -> None:
    """Write ``text`` so that ``path`` is the old file or the whole new one, never part of it.

    The text goes to a temporary file in the same directory (a rename across file systems is
    not atomic), is flushed to the disk, and is then renamed over ``path``; the directory is
    flushed last so the rename itself is not lost. Killed at any step, ``path`` still holds
    what it held before. A killed process can leave its hidden ``.<name>.*.tmp`` behind: no
    reader looks at one, and it is removed when the write fails in-process.

    With ``replace=False`` the file must not exist yet and is never replaced: it is made
    visible by a hard link, which fails with ``FileExistsError`` instead of overwriting.
    """
    directory = path.parent
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=f".{path.name}.", suffix=".tmp")
    temporary = Path(name)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(descriptor, 0o666 & ~_umask())
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, path)
        else:
            _publish_new(temporary, path)
        _fsync_directory(directory)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    temporary.unlink(missing_ok=True)


def _publish_new(temporary: Path, path: Path) -> None:
    try:
        os.link(temporary, path)
    except FileExistsError:
        raise
    except OSError:
        # A file system with no hard links: the check and the rename are two steps there.
        if path.exists():
            raise FileExistsError(errno.EEXIST, "file exists", str(path)) from None
        os.replace(temporary, path)


def write_json(path: Path, payload: Any) -> None:
    """UTF-8, real characters, and the same line endings on every platform. Atomic."""
    write_text_atomic(path, to_text(payload))


def write_new_json(path: Path, payload: Any) -> None:
    """Write a file that must not exist yet. A run already stored is never replaced."""
    write_text_atomic(path, to_text(payload), replace=False)


def write_run(path: Path, payload: dict[str, Any]) -> None:
    """Write a stored run or chain file, stamped with a digest of what is being written.

    The digest lets a later command see that the file was changed by something
    other than the rig. It catches an accidental edit; it is not tamper-proofing
    (see ``completeness``).
    """
    from synthiq_caller.completeness import stamp

    write_json(path, stamp(payload))


def write_new_run(path: Path, payload: dict[str, Any]) -> None:
    """``write_run`` for a file that must not exist yet."""
    from synthiq_caller.completeness import stamp

    write_new_json(path, stamp(payload))


def next_index(directory: Path, prefix: str) -> int:
    """One more than the highest number among ``<prefix>-NNN.json`` in ``directory``.

    Counting the files would hand out a number already in use as soon as one
    file was missing from the sequence.
    """
    highest = 0
    for path in directory.glob(f"{prefix}-*.json"):
        digits = path.stem[len(prefix) + 1 :]
        if digits.isdigit():
            highest = max(highest, int(digits))
    return highest


def utf8_console() -> None:
    """Make printed reports UTF-8 even when redirected to a file on Windows.

    There, a redirected stdout takes the legacy code page, which either mangles
    or refuses the same characters.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")
