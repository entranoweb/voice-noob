"""What produced a directory of runs: the rig, the scenarios, the clips and the target.

A pass rate means nothing once it can no longer be tied to the scenarios that
were asked, the audio that was played, the version of the rig that graded it
and the system it was pointed at. Every batch therefore writes an entry into
``manifest.json`` in its run directory before it places a call, and closes it
when it ends:

    {"version": 1, "entries": [
      {"kind": "batch", "id": "b001", "started": "...", "ended": "...",
       "argv": ["batch", "..."],
       "rig": {"version": "0.1.0", "commit": "<sha>", "dirty": false},
       "scenarios": {"directory": "set-a", "files": {"01-x.json": "<sha256>"},
                     "set_sha256": "<sha256>"},
       "clips": {"banks": [{"directory": "clips", "manifest_sha256": "...",
                            "overrides_sha256": "...", "clips": 938}],
                 "played": 14, "played_sha256": "...", "unavailable": []},
       "target": {"label": "", "version_label": "", "agent": "", "leg": "", "trace": "",
                  "profile": {"file": "", "name": "", "sha256": ""}},
       "rehearsal": false, "seed": null, "order": "file name order, not shuffled"},
      {"kind": "regrade", "id": "g001", "at": "...", "rig": {...},
       "scenarios": {...}, "changed": 3}
    ]}

A directory can hold more than one batch, so every stored run carries the id of
the entry it was made under (``"batch": "b001"``). Entries are kept in the order
they happened. A ``regrade`` grades the stored calls again against the scenarios
as they are now, so from then on those calls answer to the regrade's scenario
hashes, not to the ones they were placed under.

Text files are hashed with their line endings normalised, so the same scenario
checked out on Windows and on Linux has one hash. Audio is hashed as it is.

Nothing here reads the network. A target's ``version_label`` is what the operator typed
(``--target-version``). It is a label for the batch, not a finding: the version each call
reached is on the run itself (``record.provider_meta``, from the call's own trace), and
reports say so when the two disagree. Manifests written before this kept it as ``version``.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path
from typing import Any

from synthiq_caller import attempts, completeness
from synthiq_caller.chain import Chain, variables_in
from synthiq_caller.clips import OVERRIDES_FILE, ClipBank
from synthiq_caller.completeness import Unreadable, read_json, read_runs
from synthiq_caller.jsonio import write_json
from synthiq_caller.scenario import Scenario

MANIFEST_FILE = "manifest.json"
VERSION = 1
# The hash given to a run whose scenario version nobody recorded.
UNRECORDED = "unrecorded"
ORDER = "file name order, not shuffled"
_TEXT = {".json", ".yaml", ".yml", ".csv", ".toml", ".txt"}


class MixedScenarios(ValueError):
    """Runs graded against different versions of the same scenario file."""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def file_hash(path: Path) -> str:
    """SHA-256 of a file; a text file's line endings do not change it."""
    data = path.read_bytes()
    if path.suffix.lower() in _TEXT:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def set_hash(hashes: dict[str, str]) -> str:
    """One hash for a set of named hashes, whatever order they were gathered in."""
    lines = "".join(f"{name}\n{value}\n" for name, value in sorted(hashes.items()))
    return hashlib.sha256(lines.encode("utf-8")).hexdigest()


def scenario_identity(directory: str | Path, names: list[str]) -> dict[str, Any]:
    """The scenario and chain files a batch was given, each with its hash."""
    root = Path(directory)
    files = {name: file_hash(root / name) for name in sorted(set(names))}
    return {"directory": root.name, "files": files, "set_sha256": set_hash(files)}


def clip_identity(bank: ClipBank, played: list[str]) -> dict[str, Any]:
    """Which clip bank this was, and a hash of the audio the scenarios name."""
    banks = []
    for folder in bank.directories:
        sheet, overrides = folder / "manifest.csv", folder / OVERRIDES_FILE
        banks.append(
            {
                "directory": folder.name,
                "manifest_sha256": file_hash(sheet) if sheet.exists() else "",
                "overrides_sha256": file_hash(overrides) if overrides.exists() else "",
                "clips": sum(1 for _ in folder.glob("*.wav")),
            }
        )
    hashes: dict[str, str] = {}
    unavailable: list[str] = []
    for name in sorted(set(played)):
        try:
            hashes[name] = file_hash(bank.path(name))
        except FileNotFoundError:  # not in the bank, or ruled out by a person
            unavailable.append(name)
    return {
        "banks": banks,
        "played": len(hashes),
        "played_sha256": set_hash(hashes),
        "unavailable": unavailable,
    }


def _git(*args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parent), *args],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def rig_identity() -> dict[str, Any]:
    """The rig's version and the commit it was run from.

    ``SYNTHIQ_RIG_COMMIT`` names the commit when the rig runs from an installed
    package with no checkout around it. Without either, the commit is "unknown"
    and reports say so.
    """
    try:
        version = metadata.version("synthiq-voice-caller")
    except metadata.PackageNotFoundError:
        version = "unknown"
    stated = os.environ.get("SYNTHIQ_RIG_COMMIT", "").strip()
    if stated:
        return {"version": version, "commit": stated, "dirty": False}
    commit = _git("rev-parse", "HEAD")
    if not commit:
        return {"version": version, "commit": "unknown", "dirty": False}
    # Changes to the rig's own source that no commit holds.
    dirty = bool(_git("status", "--porcelain", "--", "."))
    return {"version": version, "commit": commit, "dirty": dirty}


def target_identity(
    *,
    label: str = "",
    version: str = "",
    agent: str = "",
    leg: str = "",
    trace: str = "",
    profile_path: str = "",
) -> dict[str, Any]:
    profile = {"file": "", "name": "", "sha256": ""}
    if profile_path:
        path = Path(profile_path)
        data = json.loads(path.read_text(encoding="utf-8"))
        name = str(data.get("name", "")) if isinstance(data, dict) else ""
        profile = {"file": path.name, "name": name, "sha256": file_hash(path)}
    return {
        "label": label,
        # The operator's own label (--target-version). It is never the version a call
        # reached: that is read from each call's own trace (``record.provider_meta``).
        "version_label": version,
        "agent": agent,
        "leg": leg,
        "trace": trace,
        "profile": profile,
    }


def load(directory: str | Path) -> dict[str, Any] | None:
    """The directory's manifest, or None when it has none (runs made before there was one)."""
    path = Path(directory) / MANIFEST_FILE
    if not path.exists():
        return None
    data: Any = read_json(path)
    if not isinstance(data, dict) or data.get("version") != VERSION:
        raise Unreadable(f"{path}: not a version {VERSION} run manifest")
    entries = data.get("entries")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        raise Unreadable(f"{path}: a manifest holds a list of entries")
    return data


def _save(directory: Path, manifest: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / MANIFEST_FILE, manifest)


def _next_id(manifest: dict[str, Any], prefix: str) -> str:
    used = [
        int(str(e.get("id", ""))[1:])
        for e in manifest["entries"]
        if str(e.get("id", "")).startswith(prefix) and str(e.get("id", ""))[1:].isdigit()
    ]
    return f"{prefix}{max(used, default=0) + 1:03d}"


def open_batch(
    directory: str | Path,
    *,
    argv: list[str],
    scenarios: dict[str, Any],
    clips: dict[str, Any],
    target: dict[str, Any],
    rehearsal: bool = False,
    repeats: int = 1,
    allow_mutating: str = "none",
    seed: int | None = None,
    started: str = "",
    plan: list[dict[str, Any]] | None = None,
    settings: dict[str, Any] | None = None,
) -> str:
    """Record a batch that is about to start; returns the id its runs must carry.

    ``plan`` is every call the batch means to place, written before the first one:
    ``{"file": ..., "repeat": n, "kind": "run" | "chain"}``. What the directory
    holds afterwards is compared with it (``completeness``). Without one the
    batch is recorded as it was before plans existed, and its completeness is
    "unknown".
    """
    root = Path(directory)
    manifest = load(root) or {"version": VERSION, "entries": []}
    entry_id = _next_id(manifest, "b")
    manifest["entries"].append(
        {
            "kind": "batch",
            "id": entry_id,
            "started": started or now(),
            "ended": None,
            "argv": list(argv),
            "rig": rig_identity(),
            "scenarios": scenarios,
            "clips": clips,
            "target": target,
            "rehearsal": rehearsal,
            "repeats": repeats,
            "allow_mutating": allow_mutating,
            # File name order unless the batch was shuffled; then the seed reproduces it.
            "seed": seed,
            "order": ORDER if seed is None else f"shuffled with seed {seed}",
        }
    )
    if plan is not None:
        entry = manifest["entries"][-1]
        entry["plan"] = {"units": plan}
        entry["status"] = "running"
        entry["held_back"] = []
    if settings is not None:
        # What ``batch --resume`` must find unchanged before it places another call.
        entry["settings"] = settings
        entry["fingerprint"] = fingerprint(settings)
    _save(root, manifest)
    return entry_id


def close_batch(
    directory: str | Path,
    entry_id: str,
    *,
    ended: str = "",
    status: str = "finished",
    held_back: list[dict[str, Any]] | None = None,
) -> None:
    """Close a batch entry. ``status`` is "finished", "interrupted" or "failed"; a batch
    that ends any other way than "finished" is incomplete whatever it recorded.
    ``held_back`` are the planned calls the rig chose not to place, each with its reason:
    they are accounted for, and reported as not run."""
    root = Path(directory)
    manifest = load(root)
    if manifest is None:
        return
    for entry in manifest["entries"]:
        if entry.get("id") == entry_id:
            entry["ended"] = ended or now()
            if "plan" in entry:
                entry["status"] = status
                entry["held_back"] = held_back or []
    _save(root, manifest)


def record_regrade(
    directory: str | Path, *, scenarios: dict[str, Any], changed: int, argv: list[str]
) -> str:
    """Record that the stored calls were graded again, and against which scenarios."""
    root = Path(directory)
    manifest = load(root) or {"version": VERSION, "entries": []}
    entry_id = _next_id(manifest, "g")
    manifest["entries"].append(
        {
            "kind": "regrade",
            "id": entry_id,
            "at": now(),
            "argv": list(argv),
            "rig": rig_identity(),
            "scenarios": scenarios,
            "changed": changed,
        }
    )
    _save(root, manifest)
    return entry_id


def _runs(directory: Path) -> list[tuple[str, str, str]]:
    """(run file, scenario file, batch id) for every stored run."""
    return [
        (path.name, str(payload.get("scenario_file", "")), str(payload.get("batch", "")))
        for path, payload in read_runs(directory)
    ]


def run_hashes(directory: str | Path) -> dict[str, dict[str, int]]:
    """For each scenario file with stored runs: the scenario hashes they answer to.

    ``{scenario file: {hash: number of runs}}``. A run answers to the scenario
    of the last regrade that covered its file, or else to the scenario it was
    placed under. A run nobody recorded either for answers to ``UNRECORDED``.
    """
    root = Path(directory)
    manifest = load(root)
    entries = manifest["entries"] if manifest else []
    position = {str(e.get("id")): index for index, e in enumerate(entries)}
    found: dict[str, dict[str, int]] = {}
    for _, file, batch in _runs(root):
        placed = position.get(batch, -1)
        answer = UNRECORDED
        if placed >= 0:
            answer = entries[placed].get("scenarios", {}).get("files", {}).get(file, UNRECORDED)
        for entry in entries[placed + 1 :]:
            covered = entry.get("scenarios", {}).get("files", {})
            if entry.get("kind") == "regrade" and file in covered:
                answer = covered[file]
        tally = found.setdefault(file, {})
        tally[answer] = tally.get(answer, 0) + 1
    return found


def mixed(directories: list[Path] | list[str]) -> dict[str, list[str]]:
    """Scenario files whose runs, across ``directories``, answer to more than one hash."""
    seen: dict[str, set[str]] = {}
    for directory in directories:
        for file, tally in run_hashes(directory).items():
            seen.setdefault(file, set()).update(tally)
    return {file: sorted(hashes) for file, hashes in sorted(seen.items()) if len(hashes) > 1}


def refuse_mixed(
    directories: list[Path] | list[str],
    *,
    allow: bool = False,
    remedy: str = "Regrade them against one version, or leave the older runs out",
) -> dict[str, list[str]]:
    """Raise ``MixedScenarios`` when runs of one scenario file answer to different versions of it.

    Returns what was mixed (empty when nothing was), for a caller that was told
    to go on and must still say so.
    """
    found = mixed(directories)
    if found and not allow:
        shown = list(found.items())[:5]
        detail = "; ".join(f"{file}: {', '.join(h[:12] for h in hashes)}" for file, hashes in shown)
        if len(found) > len(shown):
            detail += f"; and {len(found) - len(shown)} more file(s)"
        raise MixedScenarios(
            "these runs were made against different versions of the same scenario file, so "
            f"they are not one test ({detail}). {remedy}; or pass --allow-mixed-scenarios to "
            "go on and have it recorded."
        )
    return found


def named_clips(
    scenarios: list[tuple[str, Scenario]], chains: list[tuple[str, Chain]]
) -> list[str]:
    """Every clip the scenarios and chains name outright (one chosen by a captured value aside)."""
    names = [clip for _, s in scenarios for step in s.steps for clip in step.clips]
    names += [clip for _, s in scenarios if s.fallback is not None for clip in s.fallback.clips]
    names += [
        str(clip)
        for _, chain in chains
        for call in chain.calls
        for raw in [*call.raw.get("steps", ()), call.raw.get("fallback") or {}]
        for clip in raw.get("clips", ())
        if not variables_in(clip)
    ]
    return names


def plan_units(
    scenarios: list[tuple[str, Scenario]], chains: list[tuple[str, Chain]], repeats: int
) -> list[dict[str, Any]]:
    """Every call a batch will be asked to place, in the order it will be asked."""
    units = [
        {"file": file, "repeat": repeat, "kind": "run"}
        for repeat in range(1, repeats + 1)
        for file, _ in scenarios
    ]
    units += [
        {"file": file, "repeat": repeat, "kind": "chain"}
        for repeat in range(1, repeats + 1)
        for file, _ in chains
    ]
    return units


def phone_identity(args: Any) -> dict[str, Any]:
    """Who a phone batch rings and how, spelt one way. No credentials: numbers and an address.

    A batch resumed against another ``--to`` would test a different line under the same name.
    """
    from synthiq_caller.numbers import allowed_numbers

    raw = str(getattr(args, "allowed_numbers", "") or "")
    try:
        from synthiq_caller.phone_batch import environment

        allowed: Any = sorted(allowed_numbers(raw, environment(getattr(args, "env_file", None))))
    except Exception:  # noqa: BLE001 - an unreadable list is itself a difference to show
        allowed = raw
    url = str(getattr(args, "public_url", "") or "").strip().rstrip("/")
    scheme, sep, rest = url.partition("://")
    host, slash, path = rest.partition("/")
    url = f"{scheme.lower()}{sep}{host.lower()}{slash}{path}"
    return {
        "to": str(getattr(args, "to", "") or "").strip(),
        "from": str(getattr(args, "from_number", "") or "").strip(),
        "allowed_numbers": allowed,
        "public_url": url,
        "record": not getattr(args, "no_record", False),
        "audio": not getattr(args, "no_audio", False),
    }


def settings_for(
    args: Any,
    directory: str | Path,
    scenarios: list[tuple[str, Scenario]],
    chains: list[tuple[str, Chain]],
    bank: ClipBank,
) -> dict[str, Any]:
    """Everything about a batch that decides which calls are placed and how they are graded.

    Two batches with equal settings are one test, so ``--resume`` may finish the one with the
    other's command line. Not in it: where the output goes, pacing (``--settle``,
    ``--name-budget``) and the order shown on screen.
    """
    leg = str(getattr(args, "leg", "") or "")
    repeats = getattr(args, "repeats", 1)
    return {
        "scenarios": scenario_identity(
            directory, [file for file, _ in scenarios] + [file for file, _ in chains]
        )["files"],
        "plan": plan_units(scenarios, chains, repeats),
        "clips_played_sha256": clip_identity(bank, named_clips(scenarios, chains))["played_sha256"],
        "leg": leg,
        "repeats": repeats,
        "allow_mutating": getattr(args, "allow_mutating", "none"),
        "seed": getattr(args, "shuffle_seed", None),
        "target": target_identity(
            label=getattr(args, "target_label", ""),
            version=getattr(args, "target_version", ""),
            agent=getattr(args, "agent", ""),
            leg=leg,
            trace="" if getattr(args, "no_trace", False) else (getattr(args, "trace", "") or ""),
            profile_path=getattr(args, "target", ""),
        ),
        "phone": phone_identity(args) if leg == "phone" else {},
        "allow": {
            name: bool(getattr(args, name, False))
            for name in (
                "allow_ungradeable",
                "allow_unverified_clips",
                "allow_unknown_provenance",
                "allow_missing_consent",
            )
        },
    }


def fingerprint(settings: dict[str, Any]) -> str:
    """SHA-256 of ``settings`` in one fixed spelling."""
    text = json.dumps(settings, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if isinstance(value, dict):
        flat: dict[str, Any] = {}
        for key, inner in value.items():
            flat.update(_flatten(inner, f"{prefix}.{key}" if prefix else str(key)))
        return flat or {prefix: {}}
    return {prefix: value}


def differences(stored: dict[str, Any], now: dict[str, Any]) -> list[str]:
    """What differs between two settings, one line each, in the words of the command line."""
    before, after = _flatten(stored), _flatten(now)
    lines: list[str] = []
    for key in sorted(set(before) | set(after)):
        if key == "plan" or key.startswith("plan."):
            continue  # follows from the scenarios and repeats, which are named below
        if key.startswith("scenarios."):
            name = key.removeprefix("scenarios.")
            if key not in before:
                lines.append(f"scenario file {name} was added")
            elif key not in after:
                lines.append(f"scenario file {name} is gone")
            elif before[key] != after[key]:
                lines.append(f"scenario file {name} was edited")
        elif before.get(key) != after.get(key):
            lines.append(f"{key}: {before.get(key)!r} when the batch began, {after.get(key)!r} now")
    if not lines and stored.get("plan") != now.get("plan"):
        lines.append("plan: the calls to place are not the calls that were planned")
    return lines


class ResumeRefused(ValueError):
    """``batch --resume`` will not go on: continuing could place calls that are not the batch's."""


@dataclass
class Resume:
    """What a resumed batch has already done and what is left."""

    entry_id: str
    remaining: list[dict[str, Any]]
    skip: set[tuple[str, str, int]]
    ran: int
    chains: int
    # Slots whose call was started (an attempt note exists) but whose run was never stored:
    # the call may have rung. Not in ``remaining`` unless the operator asked to dial them again.
    unrecorded: list[dict[str, Any]] = field(default_factory=list)
    # Those same slots when ``--redial-unrecorded`` put them back in ``remaining``.
    redialled: list[dict[str, Any]] = field(default_factory=list)


def _unit(kind: str, file: Any, repeat: Any) -> tuple[str, str, int]:
    return kind, str(file), repeat if isinstance(repeat, int) else 0


def plan_resume(
    directory: str | Path, settings: dict[str, Any], *, redial_unrecorded: bool = False
) -> Resume:
    """Work out what is left of an unfinished batch, or raise ``ResumeRefused`` and say why.

    Raises ``completeness.Unreadable`` (naming each file) when a stored file is torn:
    guessing what a torn run held could place a call twice.
    """
    root = Path(directory)
    shape = completeness.check(root)
    if shape.status == completeness.ALTERED:
        raise ResumeRefused(
            "a stored run is not as the rig wrote it, so what was done cannot be trusted: "
            + "; ".join(shape.problems[:4])
        )
    document = load(root)
    planned = [
        e
        for e in (document or {}).get("entries", [])
        if e.get("kind") == "batch" and isinstance(e.get("plan"), dict)
    ]
    if not planned:
        raise ResumeRefused(
            f"nothing to resume: {root} holds no batch with a recorded plan (batches made before "
            "plans were recorded cannot be resumed)"
        )
    entry = planned[-1]
    batch = str(entry.get("id"))
    if entry.get("status") == "finished":
        raise ResumeRefused(
            f"nothing to resume: batch {batch} in {root} finished; every planned call is "
            "accounted for"
        )
    stored = entry.get("settings")
    if not isinstance(stored, dict) or not entry.get("fingerprint"):
        raise ResumeRefused(
            f"batch {batch} in {root} has no fingerprint of its scenarios and settings (it was "
            "started before resume existed), so it cannot be checked against this command line; "
            "start a new directory"
        )
    if entry["fingerprint"] != fingerprint(settings) or fingerprint(stored) != fingerprint(
        settings
    ):
        found = differences(stored, settings) or ["the stored fingerprint does not match"]
        raise ResumeRefused(
            f"these are not the scenarios and settings batch {batch} began with, so it would not "
            "be one test: " + "; ".join(found[:6]) + ". Nothing was placed."
        )
    done: set[tuple[str, str, int]] = set()
    cut_off: dict[tuple[str, str, int], int] = {}
    ran = chains = 0
    for _path, run in completeness.read_runs(root):
        if run.get("batch") != batch:
            continue
        ran += 1
        link = run.get("chain")
        if isinstance(link, dict):
            key = _unit("chain", link.get("file"), run.get("repeat"))
            cut_off[key] = cut_off.get(key, 0) + 1
        else:
            done.add(_unit("run", run.get("scenario_file"), run.get("repeat")))
    for _path, chain in completeness.read_runs(root, "chain-*.json"):
        if chain.get("batch") == batch:
            chains += 1
            done.add(_unit("chain", chain.get("chain_file"), chain.get("repeat")))
    for key, count in sorted(cut_off.items()):
        if key not in done:
            raise ResumeRefused(
                f"chain {key[1]} (repeat {key[2]}) was cut off after {count} stored call(s). "
                "Resuming it would re-dial calls that already happened and a chain cannot "
                "continue from the middle; move those run files out and start the chain again "
                "in a new directory. Nothing was placed."
            )
    # Only this batch's own notes count. A directory can hold earlier batches, and their notes
    # are keyed by the same slots; a slot an earlier batch placed says nothing about this one.
    tried = {
        key: note for key, note in attempts.read_all(root).items() if note.get("batch") == batch
    }
    remaining: list[dict[str, Any]] = []
    unrecorded: list[dict[str, Any]] = []
    redialled: list[dict[str, Any]] = []
    skip = set(done)
    for unit in entry["plan"].get("units", []):
        key = _unit(unit.get("kind", "run"), unit.get("file"), unit.get("repeat"))
        if key in done:
            continue
        if key in tried:
            if not redial_unrecorded:
                # Started, never stored: it may have rung. Placing it again could ring twice.
                unrecorded.append(unit)
                skip.add(key)
                continue
            redialled.append(unit)
        remaining.append(unit)
    return Resume(batch, remaining, skip, ran, chains, unrecorded, redialled)


def reopen_batch(directory: str | Path, resume: Resume, *, argv: list[str], stored: int) -> None:
    """Mark the batch running again, and record that it was resumed and how much was left."""
    root = Path(directory)
    document = load(root)
    if document is None:
        raise ResumeRefused(f"{root}: the manifest is gone")
    for entry in document["entries"]:
        if entry.get("id") == resume.entry_id:
            entry["status"] = "running"
            entry["ended"] = None
            entry.setdefault("resumes", []).append(
                {
                    "at": now(),
                    "argv": list(argv),
                    "already_stored": stored,
                    "to_place": len(resume.remaining),
                }
            )
    _save(root, document)


def open_for(
    args: Any,
    out: Path,
    directory: str | Path,
    scenarios: list[tuple[str, Scenario]],
    chains: list[tuple[str, Chain]],
    bank: ClipBank,
) -> str:
    """Open a batch entry from a parsed command line. The leg is recorded as it was named:
    a direct socket, a phone line, or ``fake`` (a rehearsal, and marked as one)."""
    leg = str(getattr(args, "leg", "") or "")
    repeats = getattr(args, "repeats", 1)
    return open_batch(
        out,
        plan=plan_units(scenarios, chains, repeats),
        settings=settings_for(args, directory, scenarios, chains, bank),
        argv=list(getattr(args, "argv_raw", [])),
        scenarios=scenario_identity(
            directory, [file for file, _ in scenarios] + [file for file, _ in chains]
        ),
        clips=clip_identity(bank, named_clips(scenarios, chains)),
        target=target_identity(
            label=getattr(args, "target_label", ""),
            version=getattr(args, "target_version", ""),
            agent=getattr(args, "agent", ""),
            leg=leg,
            trace="" if getattr(args, "no_trace", False) else (getattr(args, "trace", "") or ""),
            profile_path=getattr(args, "target", ""),
        ),
        rehearsal=leg == "fake",
        repeats=repeats,
        allow_mutating=getattr(args, "allow_mutating", "none"),
        seed=getattr(args, "shuffle_seed", None),
    )
