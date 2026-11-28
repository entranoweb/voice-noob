"""Send a directory of runs to a Synthiq Voice server, where the dashboard can show it.

    synthiq-caller upload runs/ --api https://voice.example.com \\
        --workspace <workspace id> --target-label "receptionist, test copy"

A batch is a directory: one ``run-NNN.json`` per call, one ``chain-NNN.json`` per
chain and a ``batch.json``. This command packs them into a single document (a
"bundle") and posts it. The server stores every file as it was written, so a
field added to the result format later is not lost by uploading today.

The upload is idempotent. The first upload of a directory writes ``upload.json``
beside the runs with a run id; every later upload of that directory uses the same
id, so sending it twice stores it once. If the directory has changed since (a
regrade, say) the server refuses the upload unless ``--replace`` is given, so a
result somebody has already read is never overwritten by accident.

The API token is read from the environment (``SYNTHIQ_API_TOKEN`` unless
``--token-env`` names another variable) or from ``--env-file``. It is never
printed and never written to the bundle.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

import httpx

from synthiq_caller import completeness
from synthiq_caller.jsonio import write_json
from synthiq_caller.report import Summary, failing_step, summarise

BUNDLE_FORMAT = "synthiq-caller-bundle"
BUNDLE_VERSION = 1
MARKER = "upload.json"
# The server refuses anything larger; saying so here saves a long failed upload.
MAX_BUNDLE_BYTES = 25 * 1024 * 1024
DEFAULT_TOKEN_ENV = "SYNTHIQ_API_TOKEN"  # noqa: S105 - the name of a variable, not a secret


class UploadError(Exception):
    """The upload could not be made or was refused; the message is fit to print."""


def _summary_json(summary: Summary) -> dict[str, Any]:
    """The summary as plain JSON: its per-version tallies are keyed by tuples, so list them."""
    data = asdict(summary)
    data["versions"] = [summary.versions[k].to_json() for k in sorted(summary.versions)]
    return data


def rig_version() -> str:
    try:
        return metadata.version("synthiq-voice-caller")
    except metadata.PackageNotFoundError:
        return "unknown"


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")


def _times(runs: list[tuple[Path, dict[str, Any]]]) -> tuple[str | None, str | None]:
    """When the batch started and ended, as near as the files can say.

    A run file is written when its call ends, so the first call's start is that
    file's time less the call's length. Good to a few seconds, which is all a
    list of runs needs.
    """
    if not runs:
        return None, None
    stamped = sorted(
        ((path.stat().st_mtime, payload) for path, payload in runs), key=lambda x: x[0]
    )
    first_time, first = stamped[0]
    length = first.get("record", {}).get("duration_s") if isinstance(first, dict) else None
    started = first_time - (float(length) if isinstance(length, int | float) else 0.0)
    return _iso(started), _iso(stamped[-1][0])


def scenario_set_hash(directory: str | Path) -> str:
    """One hash for a directory of scenario files: their names and exact contents."""
    digest = hashlib.sha256()
    root = Path(directory)
    for path in sorted(p for p in root.iterdir() if p.suffix.lower() in (".json", ".yaml", ".yml")):
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _marker(
    root: Path, run_id: str | None, started: str | None, ended: str | None
) -> dict[str, Any]:
    """The directory's upload identity: read when it exists, written when it does not.

    Kept in the directory so the run id, and the times taken from the files
    before anything regraded them, are the same on every later upload.
    """
    path = root / MARKER
    stored: dict[str, Any] = {}
    if path.exists():
        loaded = completeness.read_json(path)
        stored = loaded if isinstance(loaded, dict) else {}
    marker = {
        "run_id": run_id or stored.get("run_id") or uuid.uuid4().hex,
        "started_at": stored.get("started_at") or started,
        "ended_at": stored.get("ended_at") or ended,
    }
    if marker != stored:
        write_json(path, marker)
    return marker


def build_bundle(
    directory: str | Path,
    *,
    target_label: str = "",
    run_id: str | None = None,
    scenarios: str | Path | None = None,
    faults: dict[str, str] | None = None,
    allow_incomplete: bool = False,
) -> dict[str, Any]:
    """Everything in a run directory as one document. Places no calls, sends nothing.

    A directory that is not what was planned (a call that never ran, a run file removed or
    changed) is refused unless ``allow_incomplete``: the server would show part of a run as
    the whole of it. A directory whose completeness is unknown is sent as it is.
    """
    root = Path(directory)
    files = sorted(root.glob("run-*.json"))
    batch_file = root / "batch.json"
    if not files and not batch_file.exists():
        raise UploadError(f"no runs found in {root}")
    shape = completeness.check(root)
    if shape.bad and not allow_incomplete:
        raise UploadError(
            "; ".join(shape.lines())
            + ". Uploading it would show part of a run as the whole of it; pass "
            "--allow-incomplete to send it anyway"
        )
    runs = [(path, completeness.read_run(path)) for path in files]
    chains = []
    for path in sorted(root.glob("chain-*.json")):
        chain = completeness.read_object(path)
        chains.append({**chain, "file": path.name} if isinstance(chain, dict) else {})
    summary = summarise(root)
    started, ended = _times(runs)
    marker = _marker(root, run_id, started, ended)
    # Calls placed against a scripted stand-in (``batch --leg fake``). Said at the
    # top of the bundle and in the label every list shows, so that a rehearsal
    # cannot be taken for a run against an agent wherever it is displayed.
    rehearsal = any(payload.get("rehearsal") for _, payload in runs)
    if rehearsal and not target_label.upper().startswith("REHEARSAL"):
        target_label = f"REHEARSAL (scripted agent): {target_label}".rstrip(": ")
    return {
        "rehearsal": rehearsal,
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "run_id": marker["run_id"],
        "rig_version": rig_version(),
        "target_label": target_label,
        "scenario_set_hash": scenario_set_hash(scenarios) if scenarios else "",
        "started_at": marker["started_at"],
        "ended_at": marker["ended_at"],
        "batch": (completeness.read_object(batch_file) if batch_file.exists() else None),
        # This package's own reading of the directory, sent beside the raw files
        # so the server can show it without knowing how it was worked out.
        "summary": {
            **_summary_json(summary),
            # The three counts, whatever the server makes of the rest: not-reached calls are in
            # "runs" and in neither "graded" nor "passed".
            "reached": summary.reached,
            "graded": summary.graded,
            "unscripted_words": summary.unscripted_words(),
