"""A durable note, written before a call is placed, that this slot of a batch was tried.

A run file is written after a call ends. If the process dies between the carrier being asked
to ring and the run file landing, the call happened and nothing records it. ``batch --resume``
must not place it again: a second call rings a real line twice for one planned call. So each
slot (a scenario or a chain, and its repeat) gets one small file, written atomically and
fsynced, before the leg is asked to dial. A slot with such a file and no stored run is one
whose outcome is not known.
"""

from __future__ import annotations

import hashlib
import time
from pathlib import Path
from typing import Any

from synthiq_caller.completeness import Unreadable, read_object
from synthiq_caller.jsonio import write_json

PATTERN = "attempt-*.json"


def _name(kind: str, file: str, repeat: int) -> str:
    digest = hashlib.sha256(file.encode("utf-8")).hexdigest()[:12]
    return f"attempt-{kind}-{digest}-{repeat:03d}.json"


def record(
    out: Path, kind: str, file: str, repeat: int, *, call: str = "", batch: str = ""
) -> None:
    """Write (whole, synced) the note for one slot. Called just before a leg dials."""
    write_json(
        out / _name(kind, file, repeat),
        {
            "kind": kind,
            "file": file,
            "repeat": repeat,
            "call": call,
            "batch": batch,
            "started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
    )


def read_all(out: Path) -> dict[tuple[str, str, int], dict[str, Any]]:
    """Every note in ``out``, keyed ``(kind, file, repeat)``. A torn one raises ``Unreadable``."""
    found: dict[tuple[str, str, int], dict[str, Any]] = {}
    problems: list[str] = []
    for path in sorted(out.glob(PATTERN)):
        try:
            note = read_object(path)
            key = (str(note["kind"]), str(note["file"]), int(note["repeat"]))
        except Unreadable as error:
            problems.append(str(error))
            continue
        except (KeyError, TypeError, ValueError):
            problems.append(f"{path}: not an attempt note (kind, file and repeat are missing)")
            continue
        found[key] = note
    if problems:
        raise Unreadable("; ".join(problems))
    return found
