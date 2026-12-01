"""Command line: run scenarios, then report.

    synthiq-caller run scenario.json --leg elevenlabs-socket --agent <id> \\
        --clips <dir> --repeats 3 --out runs/
    synthiq-caller report runs/ --fail-under 95
    synthiq-caller preflight --leg phone --public-url https://... --from +44... --to +44... \\
        --allowed-numbers allowed.txt                (places no call)
    synthiq-caller batch scenarios/example-receptionist --leg phone --public-url https://... \\
        --from +44... --to +44... --allowed-numbers allowed.txt --clips <dir> --out runs/
    synthiq-caller batch scenarios/example-receptionist --leg elevenlabs-socket --agent <id> \
        --clips <dir> --repeats 3 --out runs/        (runs lookup-only scenarios)
    synthiq-caller validate scenarios/example-receptionist --clips <dir> \
        [--check-requires-command "..."]
    synthiq-caller scorecard runs/a runs/b --out card.html [--previous last.html]
    synthiq-caller regrade runs/ --scenarios scenarios/example-receptionist   (no calls placed)
    synthiq-caller baseline runs/ --out baseline.json
    synthiq-caller compare runs-new/ --baseline baseline.json --fail-on beyond-noise
    synthiq-caller gate runs/ --rate 0.95 --confidence 0.95
    synthiq-caller acceptance runs/a runs/b --claim 0.95 --out report.html
    synthiq-caller clipbank build --recordings <dir> --out <dir outside any repo>
    synthiq-caller clipbank scenario --clips <dir> --call <call id>

Engine credentials are read from the environment (or an env file named with
``--env-file``) and are never printed or written to the output.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from synthiq_caller import batchlock, completeness, line_guard, manifest
from synthiq_caller.batch import (
    ALLOWED,
    BatchResult,
    Blocked,
    Hooks,
    NameBudget,
    NoHooks,
    ShellHooks,
    load_chains,
    load_scenarios,
    regrade,
    regrade_chains,
    reread_missing_traces,
    run_batch,
    runs_matching,
)
from synthiq_caller.chain import Chain
from synthiq_caller.cli_guard import NothingToRun, guarded, require_runs
from synthiq_caller.clips import ClipBank
from synthiq_caller.compare import (
    compare,
    comparison_failures,
    load_baseline,
    make_baseline,
    render_comparison,
    save_baseline,
)
from synthiq_caller.compare import (
    version_lines as compare_version_lines,
)
from synthiq_caller.director import RunRecord
from synthiq_caller.jsonio import utf8_console
from synthiq_caller.leg import Leg
from synthiq_caller.manifestcsv import ManifestError
from synthiq_caller.prereq import CommandChecker, HttpChecker, PrereqChecker
from synthiq_caller.readback import CommandReadBack, HttpReadBack, NoReadBack, ReadBack
from synthiq_caller.regions import add_region_argument, api_from_args
from synthiq_caller.report import (
    ACCEPTANCE_MIN_REACHED,
    DEFAULT_MIN_REACHED,
    fail_under_exit,
    gate_reading,
    render,
    rig_failed_line,
    summarise,
)
from synthiq_caller.reset import CommandReset, HttpReset, NoReset, Reset
from synthiq_caller.scenario import Scenario, ScenarioError, load_scenario
from synthiq_caller.stats import describe
from synthiq_caller.traces.base import TraceReader
from synthiq_caller.validation import (
    load_problems,
    missing_clip_problems,
    proves_problems,
    ungradeable_problems,
    validate_bank,
    validate_directory,
)
from synthiq_caller.versions import (
    NOT_OBSERVED,
    MixedVersions,
    graded_groups,
    none_observed,
    operator_labels,
    refuse_mixed,
)


def _secret(name: str, env_file: str | None) -> str:
    value = os.environ.get(name, "")
    if not value and env_file:
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            if line.startswith(f"{name}="):
                value = line.split("=", 1)[1].strip().strip('"').strip("'")
    if not value:
        raise SystemExit(f"{name} is not set (environment or --env-file)")
    return value


TRACES = ("elevenlabs", "retell", "vapi", "synthiq")


def _trace_reader(args: argparse.Namespace) -> TraceReader:
    """The only place a trace source's name is turned into a reader.

    The reader must belong to the platform the call reached: its call reference
    is what the leg hands over.
    """
    choice = getattr(args, "trace", None) or "elevenlabs"
    if choice == "retell":
        from synthiq_caller.traces.retell import RetellTraceReader

        return RetellTraceReader(_secret("RETELL_API_KEY", args.env_file))
    if choice == "vapi":
        from synthiq_caller.traces.vapi import VapiTraceReader

        return VapiTraceReader(_secret("VAPI_API_KEY", args.env_file))
    if choice == "synthiq":
        from synthiq_caller.traces.synthiq import SynthiqTraceReader

        return SynthiqTraceReader(
            _secret("SYNTHIQ_API_URL", args.env_file), _secret("SYNTHIQ_API_TOKEN", args.env_file)
        )
    if choice != "elevenlabs":
        raise SystemExit(f"unsupported --trace {choice!r} (supported: {', '.join(TRACES)})")
    from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader

    return ElevenLabsTraceReader(
        _secret("ELEVENLABS_API_KEY", args.env_file), api=api_from_args(args)
    )


LEGS = ["elevenlabs-socket", "phone", "fake"]


def _build_fake(args: argparse.Namespace, scenario_file: str) -> tuple[Leg, TraceReader | None]:
    """A scripted stand-in for the agent: a rehearsal of the rig, not a test of anything."""
    from synthiq_caller.legs.fake import FakeLeg, ScriptedTraceReader, script_for

    if not getattr(args, "fake_agent", ""):
        raise SystemExit("--fake-agent (a script file, or a directory of them) is required")
    script = script_for(args.fake_agent, scenario_file)
    return FakeLeg(list(script.lines)), ScriptedTraceReader(script.trace)


def _build(args: argparse.Namespace) -> tuple[Leg, TraceReader | None]:
    """The only place a leg name is turned into engine-specific objects."""
    if args.leg == "elevenlabs-socket":
        from synthiq_caller.legs.elevenlabs_socket import ElevenLabsSocketLeg

        if not args.agent:
            raise SystemExit("--agent is required for the elevenlabs-socket leg")
        key = _secret("ELEVENLABS_API_KEY", args.env_file)
        out = getattr(args, "out", None)
        leg = ElevenLabsSocketLeg(
            key,
            args.agent,
            api=api_from_args(args),
            keypad_as_message=getattr(args, "keypad_as_message", False),
            audio_dir=str(Path(out) / "audio")
            if out and not getattr(args, "no_audio", False)
            else "",
        )
        return leg, _trace_reader(args)
    raise SystemExit(f"unknown or unbuilt leg: {args.leg}")


def _print_grade(index: int, payload: dict[str, Any]) -> None:
    g = payload["grade"]
    record = payload["record"]
    print(f"\nrun {index}: {g['outcome']}  ({record['duration_s']}s, {record['ended']})")
    if g.get("fault") or g.get("reason"):
        print(f"  fault: {g.get('fault') or '-'}  {g.get('reason', '')}")
    for check in g["checks"]:
        print(f"  [{'pass' if check['passed'] else 'FAIL'}] {check['what']}")
    if g["fields"]:
        print(
            f"  {'field':<14} {'said':<22} {'heard':<26} {'stored':<24} {'stored from':<12} verdict"
        )
        for row in g["fields"]:
            print(
                f"  {row['field']:<14} {str(row['said'])[:21]:<22} "
                f"{str(row['heard'] or '-')[:25]:<26} {str(row['stored'] or '-')[:23]:<24} "
                f"{(row.get('stored_source') or '-'):<12} {row['verdict']}"
            )
    if payload.get("trace_error"):
        print(f"  trace could not be read: {payload['trace_error']}")
    if payload.get("read_back_error"):
        print(f"  read-back failed, tool calls used for 'stored': {payload['read_back_error']}")


def report(
    directory: str,
    *,
    details: bool = True,
    fail_under: float | None = None,
    min_reached: float = DEFAULT_MIN_REACHED,
    max_unjudged: float = 0.1,
    allow_held_back: bool = False,
) -> int:
    require_runs(directory)
    shape = completeness.check(directory)  # raises Unreadable before anything is printed
    if details:
        for index, (_path, payload) in enumerate(
            completeness.read_runs(directory, need=("grade",)), start=1
        ):
            _print_grade(index, payload)
        print()
    summary = summarise(directory)
    print(render(summary, operator_labels(directory)))
    print()
    for line in shape.lines():
        print(line)
    code, line = fail_under_exit(
        summary, fail_under, shape, min_reached, max_unjudged, allow_held_back
    )
    if line:
        print(f"\n{line}")
    return code


BANK_LINES = 10  # findings of one kind listed before the rest are only counted


def validate(args: argparse.Namespace) -> int:
    """Parse every scenario and chain; check clips against a bank and prerequisites if asked.

    A prerequisite is "unchecked" unless a checker was given: this command has no
    way of its own to look inside the system under test.
    """
    checker: PrereqChecker | None = None
    if args.check_requires_command:
        checker = CommandChecker(args.check_requires_command, timeout_s=args.check_requires_timeout)
    elif args.check_requires_url:
        checker = HttpChecker(
            args.check_requires_url,
            secret=_named_secret(args.check_requires_secret_env, args.env_file),
            header=args.check_requires_header,
            timeout_s=args.check_requires_timeout,
        )
    if not Path(args.scenarios).is_dir():
        print(f"ERROR: {args.scenarios}: not a directory of scenarios; nothing was checked")
        return 2
    try:
        rows = validate_directory(
            args.scenarios, _bank(args) if args.clips else None, checker, _target(args)
        )
    except (ScenarioError, ValueError) as error:
        # A file that does not load is an error with or without --strict.
        for line in load_problems(args.scenarios, _target(args)) or [str(error)]:
            print(f"ERROR: {line}")
        return 1
    if not rows:
        # Nothing checked is not a check that passed.
        print(f"ERROR: {args.scenarios}: no scenario or chain files; nothing was checked")
        return 2
    for row in rows:
        print(row.line())
    findings = validate_bank(_bank(args)) if args.clips else []
    if findings:
        print(f"\nclip bank ({len(findings)} finding(s)):")
        shown: dict[str, int] = {}
        for finding in findings:
            shown[finding.kind] = shown.get(finding.kind, 0) + 1
            if finding.problem or shown[finding.kind] <= BANK_LINES:
                print("  " + finding.line())
        for kind, count in shown.items():
            if count > BANK_LINES and kind not in (
                "past retention",
                "invalid field",
                "consent record missing",
                "unfinished removal",
                "unusable audio",
            ):
                print(f"  ... {count - BANK_LINES} more {kind} finding(s) not listed")
    unchecked = sum(row.requires_state == "unchecked" for row in rows)
    if unchecked:
        print(
            f"\n{unchecked} file(s) require something of the system under test that was not "
            "checked (--check-requires-command or --check-requires-url)."
        )
    ungradeable = sum(not row.states_expectations for row in rows)
    if ungradeable:
        print(
            f"\n{ungradeable} scenario(s) UNGRADEABLE until expectations are stated: they ask "
            "nothing of a call, so no call can pass them, and a batch holds them back "
            "(--allow-ungradeable)."
        )
    unproven = proves_problems(rows)
    if unproven and not args.strict:
        print(
            f"\nWARNING: {len(unproven)} scenario(s) do not say which outcome they prove "
            "(`proves`); --strict makes that an error."
        )
    strict = ungradeable_problems(rows) if args.strict else []
    for line in strict:
        print(f"ERROR: {line}")
    if strict:
        print(
            f"\n{len(strict)} scenario(s) cannot be graded and --strict is on: state their "
            "expectations (expect.*) before they go into a gate or an acceptance run."
        )
    proves_lines = unproven if args.strict else []
    for line in proves_lines:
        print(f"ERROR: {line}")
    if proves_lines:
        print(
            f"\n{len(proves_lines)} scenario(s) state no `proves` and --strict is on: say which "
            "outcome each shows, or `none` for one that shows no outcome."
        )
    missing = missing_clip_problems(rows) if args.strict else []
    for line in missing:
        print(f"ERROR: {line}")
    if missing:
        print(
            f"\n{len(missing)} scenario(s) name a removed clip and --strict is on: record the "
            "clip again and edit the step back, or take the scenario out of the set."
        )
    broken = any(row.problem for row in rows) or any(f.problem for f in findings)
    return 1 if strict or proves_lines or missing or broken else 0


def _scorecard(args: argparse.Namespace) -> int:
    from synthiq_caller import scorecard

    for directory in args.directories:  # every named directory, not just one of them
        if not any(Path(directory).glob("run-*.json")):
            raise NothingToRun(f"{directory}: no calls were placed; there is no scorecard")
    card = scorecard.build(
        [Path(d) for d in args.directories],
        faults=scorecard.load_faults(args.faults) if args.faults else None,
        previous=scorecard.load_previous(args.previous) if args.previous else None,
        title=args.title,
    )
    out = scorecard.write(card, args.out)
    print(
        f"{describe(card['passed'], card['graded'])}  (reached {card['reached']} of "
        f"{card['attempted']}, not reached {card['not_reached']})  ->  {out}"
    )
    return 0


def _gate(
    directory: str,
    rate: float,
    confidence: float,
    max_unjudged: float = 0.1,
    *,
    allow_mixed: bool = False,
    require_complete: bool = False,
    allow_held_back: bool = False,
    allow_mixed_versions: bool = False,
    min_reached: float = DEFAULT_MIN_REACHED,
) -> int:
    """Judge a batch against a claimed pass rate. Exit 0 only when it is demonstrated.

    The rule is ``report.gate_reading``; this prints it. Exit 1 when it is not
    demonstrated, which includes a directory that is not what was planned (a call
    that never ran, a run file removed or edited) and runs made against different
    versions of one scenario. Exit 2 when a file cannot be read, and when the graded calls
    reached more than one agent version (``--allow-mixed-versions`` judges each version alone),
    and when the rig could not place a call (a rig failure is never a not-reached call).
    Below ``min_reached`` of the placed calls reached, the claim is not met (exit 1).
    """
    require_runs(directory)
    root = Path(directory)
    summary = summarise(directory)
    shape = completeness.check(directory)
    try:
        manifest.refuse_mixed([root], allow=allow_mixed)
    except manifest.MixedScenarios as error:
        print(f"NOT met: {error}")
        return 1
    try:
        mixed_versions = refuse_mixed(summary.versions, allow=allow_mixed_versions)
    except MixedVersions as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    for line in shape.lines():
        print(line)
    if none_observed(summary.versions):
        print(f"NOTE: {NOT_OBSERVED}.")
    # One reading over the whole directory; when it spans versions and that was allowed,
    # one reading per version, and the claim is met only if every version meets it.
    parts = (
        [
            (f"agent version {g.label()}", summarise(directory, g_key))
            for g_key, g in _keyed(summary)
        ]
        if mixed_versions
        else [("", summary)]
    )
    if mixed_versions:
        print(
            f"--allow-mixed-versions: the graded calls reached {len(parts)} agent versions; "
            "each is judged on its own below, and the claim is met only if every one meets it."
        )
    if summary.rig_failed:
        print(f"ERROR: {rig_failed_line(summary.rig_failed, summary.runs)}", file=sys.stderr)
        return 2
    met_all = True
    for title, part in parts:
        if title:
            print(f"\n== {title}")
        met_all &= _print_gate(
            part,
            shape,
            root,
            rate,
            confidence,
            max_unjudged,
            require_complete,
            allow_held_back,
            min_reached,
        )
    return 0 if met_all else 1


def _keyed(summary: Any) -> list[tuple[Any, Any]]:
    """(group key, tally) of every group that has a graded call."""
    graded = {id(g) for g in graded_groups(summary.versions)}
    return [(k, g) for k, g in sorted(summary.versions.items()) if id(g) in graded]


def _print_gate(
    summary: Any,
    shape: Any,
    root: Path,
    rate: float,
    confidence: float,
    max_unjudged: float,
    require_complete: bool,
    allow_held_back: bool,
    min_reached: float = DEFAULT_MIN_REACHED,
) -> bool:
    """Print one gate reading; whether it was met."""
    read = gate_reading(
        summary, rate, confidence, max_unjudged, shape, allow_held_back, min_reached
    )
    if require_complete and shape.unknown:
        read.refused.append(f"completeness could not be shown: {shape.reason}")
    print(f"by call:     {read.by_call}")
    print(f"by scenario: {read.by_scenario}")
    print(
        f"attempted: {read.attempted} call(s); placed {read.placed}; reached {read.reached}; "
        f"graded {summary.graded}; passed {read.passed}; counted {read.counted}; "
        f"rig could not place {read.rig_failed}."
    )
    print(
        f"Not reached: {read.not_reached} (the call never connected or the agent never spoke; "
        f"in no pass count and no denominator; at least {read.min_reached:.0%} of the placed "
        "calls must be reached)."
    )
    print(
        f"Not judged: {read.unjudged} ({read.share:.0%} of the reached): void {read.void} "
        f"(the rig's fault, re-run them), ungraded {read.ungraded}, "
        f"ungradeable {read.ungradeable}, unscripted {read.unscripted} (fix the scenario), "
        f"not run {read.not_run}. Calls that were placed and could not be graded count against."
    )
    for note in read.warnings:
        print(f"warning: {note}")
    if read.not_enough:
        if read.reached == 0:
            print(f"NOT ENOUGH CALLS: none of {read.placed} calls were reached (not met).")
        else:
            print("NOT ENOUGH CALLS: no reached call was left to judge, so nothing is claimed.")
    print(
        f"held back: {read.held_back} of {shape.planned or read.attempted} planned call(s)"
        + (
            " (--allow-held-back: the verdict judges only the calls that ran)"
            if read.held_back and read.held_back_allowed
            else ""
        )
    )
    if read.met_calls and not read.met_scenarios:
        print("The by-call reading is met only by counting repeats as independent calls.")
    # What acceptance says about the audio, said here too. It does not change the verdict.
    for warning in _clip_warnings([root]):
        print(f"warning: {warning}")
    if read.refused:
        print("NOT met: " + "; ".join(read.refused) + ".")
        return False
    return read.met


def _clip_warnings(roots: list[Path]) -> list[str]:
    """The clip warnings acceptance gives, from the same counts (``acceptance._clips``)."""
    from synthiq_caller import acceptance

    clips = acceptance._clips(roots)
    found = []
    if clips["consent_missing"]:
        found.append(
            f"{clips['consent_missing_calls']} call(s) played a clip with no lawful basis or "
            "consent record (consent record missing), allowed for the run"
        )
    if clips["provenance_unknown"]:
        found.append(
            f"{clips['provenance_unknown_calls']} call(s) played a clip whose manifest does not "
            "say if it is a real recording or a synthetic voice (provenance unknown)"
        )
    if clips["clips_removed_calls"]:
        found.append(
            f"{clips['clips_removed_counted']} counted call(s) ({clips['clips_removed_calls']} "
            "in all) played a clip since removed with 'forget'; they stand as graded, and "
            "cannot be repeated"
        )
    if clips["unverified"]:
        found.append(
            f"{clips['unverified_calls']} call(s) played a clip whose label no person has "
            "confirmed (labels unverified): what the caller 'said' is a recogniser's reading"
        )
    return found


def _acceptance(args: argparse.Namespace) -> int:
    """Write the acceptance report. 0: the claim is met. 1: it is not. 2: no report was made."""
    from synthiq_caller import acceptance

    try:
        found = acceptance.build(
            [Path(d) for d in args.directories],
            claim=args.claim,
            confidence=args.confidence,
            max_unjudged=args.max_unjudged,
            allow_mixed=args.allow_mixed_scenarios,
            allow_mixed_versions=args.allow_mixed_versions,
            min_reached=args.min_reached,
            allow_no_manifest=args.allow_no_manifest,
            require_complete=args.require_complete,
            allow_held_back=args.allow_held_back,
            title=args.title,
        )
    except acceptance.Refused as error:
        print(f"acceptance report refused: {error}")
        print(f"ERROR: acceptance report refused: {error}", file=sys.stderr)
        return 2
    out = acceptance.write(found, args.out)
    print(f"{found['verdict']}: {found['verdict_reason']}.  ->  {out}")
    seen = found.get("agent_versions", [])
    if any(g.get("graded") for g in seen) and not any(g.get("agent_version") for g in seen):
        print(f"NOTE: {NOT_OBSERVED}.")
    return 0 if found["verdict"] == acceptance.MET else 1


TARGET_LABEL_HELP = (
    "a name for the system under test, written into the run manifest and onto reports; "
    "keep it neutral"
)
TARGET_VERSION_HELP = (
    "a label for the system under test, typed by you. It is only a label: the agent version "
    "of each call is read from that call's own provider trace, never from this, and a "
    "report says so when the two disagree"
)


def _checker(args: argparse.Namespace) -> PrereqChecker | None:
    """The checker for a scenario's ``requires``, when one was named on the command line."""
    if args.check_requires_command:
        return CommandChecker(args.check_requires_command, timeout_s=args.check_requires_timeout)
    if args.check_requires_url:
        return HttpChecker(
            args.check_requires_url,
            secret=_named_secret(args.check_requires_secret_env, args.env_file),
            header=args.check_requires_header,
            timeout_s=args.check_requires_timeout,
        )
    return None


def _bank(args: argparse.Namespace) -> ClipBank:
    try:
        return ClipBank(
            args.clips,
            extra=tuple(getattr(args, "clips_extra", None) or ()),
            allow_missing_consent=bool(getattr(args, "allow_missing_consent", False)),
        )
    except ManifestError as error:
        raise SystemExit(f"clips: {error}") from error


def _named_secret(env_name: str, env_file: str | None) -> str:
    return _secret(env_name, env_file) if env_name else ""


def _dry_secret(env_name: str, env_file: str | None, dry: bool) -> str:
    """The named secret; in a dry run a stand-in, so that none is read or needed."""
    if dry:
        return "not-read-in-a-dry-run" if env_name else ""
    return _named_secret(env_name, env_file)


def _hooks(args: argparse.Namespace) -> Hooks:
    """The batch's hooks: the command line's, else the target profile's."""
    from synthiq_caller.target import command_of

    target = _target(args)
    before: str | list[str] = args.before_call or command_of(target, "before_call")[0]
    after: str | list[str] = args.after_call or command_of(target, "after_call")[0]
    if not (before or after):
        return NoHooks()
    limits = [command_of(target, name)[1] for name in ("before_call", "after_call")]
    return ShellHooks(
        before=before,
        after=after,
        timeout_s=max([120.0, *filter(None, limits)]),
        # The profile's own after command only; one given on the command line runs always.
        after_only_when_mutating=not args.after_call
        and bool(((target or {}).get("after_call") or {}).get("only_when_mutating")),
    )


def _reset(args: argparse.Namespace, dry: bool = False) -> Reset | None:
    """The batch's reset. None means scenarios that need a clean state are not run.

    Left off the command line, it is the target profile's, when that gives one.
    ``dry`` builds it for a dry run: no secret is read.
    """
    from synthiq_caller.target import command_of

    if args.reset is None:
        command, limit = command_of(_target(args), "reset")
        return CommandReset(command, timeout_s=limit or args.reset_timeout) if command else None
    if args.reset == "none":
        return NoReset()
    if args.reset == "command":
        if not args.reset_command:
            raise SystemExit("--reset command needs --reset-command")
        return CommandReset(args.reset_command, timeout_s=args.reset_timeout)
    if args.reset == "http":
        if not args.reset_url:
            raise SystemExit("--reset http needs --reset-url")
        return HttpReset(
            args.reset_url,
            secret=_dry_secret(args.reset_secret_env, args.env_file, dry),
            header=args.reset_header,
            timeout_s=args.reset_timeout,
        )
    return None


def _read_back(args: argparse.Namespace, dry: bool = False) -> ReadBack | None:
    """The batch's read-back. None means 'stored' is what the agent's tools were sent.

    Left off the command line, it is the target profile's, when that gives one.
    """
    from synthiq_caller.target import command_of

    if args.read_back is None:
        command, limit = command_of(_target(args), "read_back")
        if command:
            return CommandReadBack(command, timeout_s=limit or args.read_back_timeout)
        return None
    if args.read_back == "none":
        return NoReadBack()
    if args.read_back == "command":
        if not args.read_back_command:
            raise SystemExit("--read-back command needs --read-back-command")
        return CommandReadBack(args.read_back_command, timeout_s=args.read_back_timeout)
    if args.read_back == "http":
        if not args.read_back_url:
            raise SystemExit("--read-back http needs --read-back-url")
        return HttpReadBack(
            args.read_back_url,
            secret=_dry_secret(args.read_back_secret_env, args.env_file, dry),
            header=args.read_back_header,
            timeout_s=args.read_back_timeout,
        )
    return None


def _clipbank(args: argparse.Namespace) -> int:
    if args.clipbank_command == "build":
        from synthiq_caller.clipbank.build import build

        given = {
            "provenance": args.provenance,
            "source_kind": args.source_kind,
            "speaker_ref": args.speaker_ref,
            "lawful_basis": args.lawful_basis,
            "consent_ref": args.consent_ref,
            "recorded_on": args.recorded_on,
            "retain_until": args.retain_until,
        }
        per_call = (
            json.loads(Path(args.call_fields).read_text(encoding="utf-8"))
            if args.call_fields
            else {}
        )
        try:
            summary = build(
                Path(args.recordings),
                Path(args.out),
                pad_s=args.pad,
                consent={k: v for k, v in given.items() if v},
                consent_by_call=per_call,
            )
        except ValueError as error:
            raise SystemExit(f"clipbank build: {error}") from error
        print(json.dumps(summary, indent=1))
        return 0
    from synthiq_caller.clipbank.from_call import scenario_from_call

    print(json.dumps(scenario_from_call(Path(args.clips), args.call), indent=2))
    return 0


def _target(args: argparse.Namespace) -> dict[str, Any] | None:
    """The profile of the system under test, when one was named."""
    from synthiq_caller.target import load_target

    path = getattr(args, "target", "")
    return load_target(path) if path else None


TARGET_HELP = (
    "the profile of the system under test (see target.py): its bookable times, time zone "
    "and fixture marks. Scenarios that leave parts of their appointment to it are not run "
    "without it"
)


def _require_something(args: argparse.Namespace, scenarios: list[Any], chains: list[Any]) -> None:
    """Nothing to run is not a run that passed: exit 2, before any leg is opened."""
    if not scenarios and not chains:
        raise NothingToRun(
            f"{args.scenarios}: no scenario or chain files"
            + (f" matching {args.only}" if args.only else "")
            + "; no call was placed"
        )
    if getattr(args, "repeats", 1) < 1:
        raise NothingToRun(f"--repeats {args.repeats} plans no call; no call was placed")


def _has_graded(scenarios: dict[str, list[int]], chains: dict[str, list[int]]) -> bool:
    """True when some scenario or chain has at least one graded call ([passed, graded])."""
    return any(v[1] > 0 for v in (*scenarios.values(), *chains.values()))


def _blocked_without_plan(directory: str | Path, shape: completeness.Completeness) -> int:
    """Calls batch.json says were blocked, for a directory that has no plan to count them from."""
    if shape.planned:
        return 0
    path = Path(directory) / "batch.json"
    if not path.exists():
        return 0
    return len(completeness.read_object(path).get("blocked", []))


def _fraction(text: str) -> float:
    """A rate, claim or confidence: a fraction strictly between 0 and 1 (0.95, not 95)."""
    try:
        value = float(text)
    except ValueError:
        value = float("nan")
    if not 0 < value < 1:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a fraction between 0 and 1: write 95% as 0.95"
        )
    return value


def _share(text: str) -> float:
    """A share: a fraction from 0 to 1 inclusive."""
    try:
        value = float(text)
    except ValueError:
        value = float("nan")
    if not 0 <= value <= 1:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not a fraction between 0 and 1: write 10% as 0.1"
        )
    return value


def _load_set(
    directory: str, target: dict[str, Any] | None, command: str
) -> tuple[list[tuple[str, Scenario]], list[tuple[str, Chain]]]:
    """Scenarios and chains of a directory, or a stop that names each file that does not load."""
    try:
        return load_scenarios(directory, target), load_chains(directory, target)
    except (ScenarioError, ValueError) as error:
        lines = load_problems(directory, target) or [str(error)]
        raise SystemExit(
            f"{command}: a scenario file does not load; nothing was run:\n  " + "\n  ".join(lines)
        ) from error


def _batch(args: argparse.Namespace) -> int:
    if args.resume:
        if args.out and Path(args.out).resolve() != Path(args.resume).resolve():
            raise manifest.ResumeRefused(
                f"--out {args.out} and --resume {args.resume} name different directories; a "
                "resumed batch goes on in its own directory (leave --out out)"
            )
        args.out = args.resume
    elif not args.out:
        raise ValueError("batch needs --out DIR for the runs, or --resume DIR to finish a batch")
    if args.redial_unrecorded and not args.resume:
        raise ValueError("--redial-unrecorded only means something with --resume DIR")
    if args.dry_run:
        return _batch_locked(args)  # places nothing and writes nothing
    with batchlock.hold(args.out):
        return _batch_locked(args)


def _batch_locked(args: argparse.Namespace) -> int:
    from synthiq_caller.target import exceeds_allowance

    target = _target(args)
    if exceeds_allowance(target, args.allow_mutating):
        # Checked before anything is loaded or run: the profile is the statement
        # of what this system may have done to it.
        raise SystemExit(
            f"--allow-mutating {args.allow_mutating} is more than the target profile "
            f"{target['name'] if target else ''!r} permits "
            f"(allow_mutating: {target['allow_mutating'] if target else ''})"
        )
    if not Path(args.scenarios).is_dir():
        raise SystemExit(f"{args.scenarios}: not a directory of scenarios; no call was placed")
    scenarios, chains = _load_set(args.scenarios, target, "batch")
    if args.only:
        scenarios = [(f, s) for f, s in scenarios if any(o in f for o in args.only)]
        chains = [(f, c) for f, c in chains if any(o in f for o in args.only)]
    args.shuffle_seed = None
    if args.seed is not None and not args.shuffle:
        raise SystemExit("--seed only means something with --shuffle; nothing was run")
    if args.shuffle:
        import secrets

        from synthiq_caller.batch import shuffled

        # The seed is recorded in the run manifest, so an order can be repeated.
        args.shuffle_seed = args.seed if args.seed is not None else secrets.randbelow(2**32)
        scenarios = shuffled(scenarios, args.shuffle_seed)
        chains = shuffled(chains, args.shuffle_seed)
        print(f"order: shuffled with seed {args.shuffle_seed} (--shuffle --seed N repeats it)")
    _require_something(args, scenarios, chains)
    hooks = _hooks(args)
    if args.dry_run:
        from synthiq_caller.plan import dry_run

        for line in dry_run(
            scenarios,
            chains,
            leg=args.leg,
            allow_mutating=args.allow_mutating,
            allow_ungradeable=args.allow_ungradeable,
            repeats=args.repeats,
            reset=_reset(args, dry=True),
            read_back=_read_back(args, dry=True),
            hooks=hooks,
            target=target,
        ):
            print(line)
        return 0
    budget = NameBudget(
        limit=args.name_budget,
        window_s=args.name_window,
        path=Path(args.name_budget_file) if args.name_budget_file else None,
    )
    out = Path(args.out)
    rehearsal = args.leg == "fake"
    if rehearsal:
        if not args.fake_agent:
            raise SystemExit("--fake-agent (a script file, or a directory of them) is required")
        print(
            "REHEARSAL: these calls go to a scripted stand-in, not an agent. Every run is "
            "marked as a rehearsal and no gate can be met by one.\n"
        )
    bank = _bank(args)
    resumed: manifest.Resume | None = None
    if args.resume:
        # Reading the stored batch places nothing, so it runs before the phone leg opens; the
        # guards below then see only the calls still to place.
        resumed = manifest.plan_resume(
            out,
            manifest.settings_for(args, args.scenarios, scenarios, chains, bank),
            redial_unrecorded=args.redial_unrecorded,
        )
    phone = None
    if args.leg == "phone":
        from synthiq_caller.phone_batch import (
            environment,
            open_phone_batch,
            refuse_long_scenarios,
        )

        # The cap counts the calls this run will place: a resume places only what is missing.
        line_guard.check_call_cap(
            line_guard.remaining_calls(resumed.remaining, chains)
            if resumed is not None
            else line_guard.planned_calls(scenarios, chains, args.repeats),
            args.repeats,
            max_calls=args.max_calls,
            allow_many=args.allow_many_calls,
        )
        refuse_long_scenarios(
            scenarios, chains, line_guard.from_arguments(args, environment(args.env_file))
        )
        # The same dial guard, allow-list and settings as a first run: resuming is not a way
        # round any of them. The line lock and gap are taken by the leg for each call placed.
        phone = open_phone_batch(args, environment(args.env_file), out)
    result = BatchResult(out=str(out), rehearsal=rehearsal)
    if resumed is not None:
        manifest.reopen_batch(out, resumed, argv=list(args.argv_raw), stored=resumed.ran)
        batch_id = resumed.entry_id
        result.ran, result.chains = resumed.ran, resumed.chains
        print(
            f"RESUMING batch {batch_id}: {resumed.ran + resumed.chains} stored call(s) stay as "
            f"they are; {len(resumed.remaining)} to place."
        )
        names = {file: s.name for file, s in scenarios} | {file: c.name for file, c in chains}
        for unit in resumed.unrecorded:
            result.blocked.append(
                Blocked(
                    str(unit["file"]),
                    names.get(str(unit["file"]), ""),
                    int(unit["repeat"]),
                    "placed, outcome not recorded: the call was started but the process stopped "
                    "before its result was stored, so it may have rung; not checked and not "
                    "dialled again (--redial-unrecorded dials it again)",
                )
            )
        if resumed.unrecorded:
            print(
                f"{len(resumed.unrecorded)} call(s) were placed but their outcome was never "
                "recorded. They are NOT dialled again and are counted as not run; pass "
                "--redial-unrecorded to dial them again."
            )
        if resumed.redialled:
            print(
                f"--redial-unrecorded: {len(resumed.redialled)} slot(s) that may already have "
                "rung are dialled again."
            )
    else:
        batch_id = manifest.open_for(args, out, args.scenarios, scenarios, chains, bank)
    status = "interrupted"

    async def go() -> BatchResult:
        nonlocal status
        try:
            await run_batch(
                scenarios,
                phone.make_leg if phone is not None else (lambda: _build(args)),
                bank,
                out,
                repeats=args.repeats,
                max_parallel=args.max_parallel,
                allow_mutating=args.allow_mutating,
                allow_ungradeable=args.allow_ungradeable,
                budget=budget,
                hooks=hooks,
                read_trace=not args.no_trace,
                turn_settings=phone.turn_settings if phone is not None else None,
                settle_s=args.settle,
                chains=chains,
                reset=_reset(args),
                read_back=_read_back(args),
                allow_unverified_clips=args.allow_unverified_clips,
                allow_unknown_provenance=args.allow_unknown_provenance,
                allow_missing_consent=args.allow_missing_consent,
                space_names=args.space_names,
                prereq=_checker(args),
                leg_name=args.leg,
                make_leg_for=(lambda file: _build_fake(args, file)) if rehearsal else None,
                rehearsal=rehearsal,
                batch_id=batch_id,
                result=result,
                write_tools=(target or {}).get("write_tools") or None,
                skip=resumed.skip if resumed is not None else (),
            )
            status = "finished"
            return result
        except Exception:
            status = "failed"
            raise
        finally:
            manifest.close_batch(
                out,
                batch_id,
                status=status,
                held_back=[
                    {"file": b.scenario_file, "repeat": b.repeat, "reason": b.reason}
                    for b in result.blocked
                ],
            )
            if phone is not None:
                await phone.aclose()

    stopped_by: list[int] = []

    def on_terminate(signum: int, _frame: Any) -> None:
        # SIGTERM stops a batch the way Ctrl-C does: the plan shows what never ran.
        stopped_by.append(signum)
        raise KeyboardInterrupt

    previous = signal.signal(signal.SIGTERM, on_terminate)
    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        planned = len(manifest.plan_units(scenarios, chains, args.repeats))
        print(
            f"\nINTERRUPTED: {result.ran} call(s) placed, {len(result.blocked)} held back, "
            f"of {planned} planned. This directory is marked incomplete: a gate, an acceptance "
            "report or a comparison over it will say so. "
            f"Finish it with: batch --resume {out}"
        )
        return 143 if stopped_by else 130
    finally:
        signal.signal(signal.SIGTERM, previous)
    print(f"ran {result.ran}, not run {len(result.blocked)}, chains {result.chains}")
    print()
    code = report(
        str(out),
        details=False,
        fail_under=args.fail_under,
        min_reached=args.min_reached,
        max_unjudged=args.max_unjudged,
        allow_held_back=args.allow_held_back,
    )
    if result.ran == 0:
        # Every call was held back: nothing was tested, whatever the report's numbers say.
        print("\nNO CALL WAS PLACED: every planned call was held back (see 'not run' above).")
        return code or 1
    return code


def _phone_arguments(parser: argparse.ArgumentParser) -> None:
    """What the phone leg needs to know, for ``batch`` and ``preflight`` alike."""
    parser.add_argument("--public-url", default="", help="https address the carrier can reach")
    parser.add_argument("--from", dest="from_number", default="", help="number to dial from")
    parser.add_argument("--to", default="", help="number to dial")
    parser.add_argument(
        "--allowed-numbers",
        default="",
        help="the only numbers that may be dialled: a file, one per line, or a comma-separated "
        "list. Nothing is dialled without it",
    )
    parser.add_argument("--host", default="0.0.0.0")  # noqa: S104 - the carrier connects in
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--transcriber", choices=["none", "scripted", "deepgram"], default="deepgram"
    )
    parser.add_argument("--agent-lines", default=None, help="one agent line per row (scripted)")
    parser.add_argument("--language", default="en-GB")
    line_guard.add_arguments(parser)


def _preflight(args: argparse.Namespace) -> int:
    from synthiq_caller.phone_batch import environment, phone_preflight, render_preflight
    from synthiq_caller.phone_server import check_public_url

    checks = asyncio.run(
        phone_preflight(
            env=environment(args.env_file),
            to_number=args.to,
            from_number=args.from_number,
            public_url=check_public_url(args.public_url),
            allowed_argument=args.allowed_numbers,
            host=args.host,
            port=args.port,
            transcriber=args.transcriber,
            trace=not args.no_trace,
        )
    )
    text, code = render_preflight(checks)
    print(text)
    return code


def _reread_reader(args: argparse.Namespace) -> TraceReader | None:
    """The reader ``regrade --reread`` fetches traces with, for the leg the runs used."""
    if args.leg != "phone":
        return _build(args)[1]
    from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader
    from synthiq_caller.traces.lookup import (
        ElevenLabsNumberTimeFinder,
        LookupTraceReader,
        calls_in,
    )

    key = _secret("ELEVENLABS_API_KEY", args.env_file)
    agent = "" if args.agent == "-" else args.agent
    api = api_from_args(args)
    finder = ElevenLabsNumberTimeFinder(key, agent_id=agent, window_s=args.trace_window, api=api)
    return LookupTraceReader(
        finder, ElevenLabsTraceReader(key, api=api), calls_in(Path(args.directory)), find_wait_s=0.0
    )


def main(argv: list[str] | None = None) -> int:
    """Run a command. A known failure stops it with ``ERROR: <message>`` on stderr and exit 2."""
    return guarded(lambda: _unreadable_stops(argv))


def _unreadable_stops(argv: list[str] | None) -> int:
    """A file that cannot be read stops the command with its name and exit 2."""
    try:
        return _main(argv)
    except completeness.Unreadable as error:
        if os.environ.get("SYNTHIQ_DEBUG") == "1":
            raise
        print(f"ERROR: {error}")
        print("Nothing was skipped: fix or remove the file, then run the command again.")
        return 2


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="synthiq-caller")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="run a scenario one or more times")
    run.add_argument("scenario")
    run.add_argument("--leg", required=True, choices=["elevenlabs-socket"])
    run.add_argument("--agent", default="")
    run.add_argument("--clips", required=True)
    run.add_argument("--repeats", type=int, default=1)
    run.add_argument("--out", required=True)
    run.add_argument("--env-file", default=None)
    add_region_argument(run)
    run.add_argument("--no-trace", action="store_true", help="do not read the agent's trace")
    run.add_argument("--no-audio", action="store_true", help="keep no per-side WAV files")
    run.add_argument("--trace", choices=TRACES, default="elevenlabs", help="where the trace is")
    run.add_argument(
        "--allow-mutating",
        choices=sorted(ALLOWED),
        default="none",
        help="what the scenario may change on the system under test; the default runs "
        "only a scenario that changes nothing",
    )
    run.add_argument("--allow-unverified-clips", action="store_true")
    run.add_argument(
        "--allow-unknown-provenance",
        action="store_true",
        help="play clips whose manifest does not say if they are real or synthetic; "
        "results are marked 'provenance unknown'",
    )
    run.add_argument(
        "--allow-missing-consent",
        action="store_true",
        help="play real clips that have no lawful basis or consent record (special-category "
        "data); results say 'consent record missing'. Not implied by --allow-unknown-provenance",
    )
    run.add_argument(
        "--allow-ungradeable",
        action="store_true",
        help="place a call for a scenario that states no expectations; it can only be ungraded",
    )
    run.add_argument("--clips-extra", action="append", default=[], help="a further clip bank")
    run.add_argument("--name-budget", type=int, default=2, help="identity checks per name")
    run.add_argument("--target-label", default="", help=TARGET_LABEL_HELP)
    run.add_argument("--target-version", default="", help=TARGET_VERSION_HELP)

    rep = sub.add_parser("report", help="summarise a directory of runs")
    rep.add_argument("directory")
    rep.add_argument("--summary-only", action="store_true", help="skip the per-call detail")
    rep.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="exit 1 when fewer than this percentage of the calls placed passed",
    )
    rep.add_argument(
        "--min-reached",
        type=_share,
        default=DEFAULT_MIN_REACHED,
        help="the least share of placed calls that must be reached (connected, the agent "
        "spoke) for the threshold to be met; fewer is exit 1. Calls the rig could not place "
        "are exit 2 whatever this says",
    )
    rep.add_argument(
        "--max-unjudged",
        type=_share,
        default=0.1,
        help="with --fail-under: the share of attempted calls that may go unjudged (void, "
        "ungraded, ungradeable, not run) before the threshold is refused (exit 1); the "
        "gate's own default",
    )
    rep.add_argument(
        "--allow-held-back",
        action="store_true",
        help="with --fail-under: judge only the calls that ran when the rig held some planned "
        "calls back. Without it a held-back call means the threshold is not met",
    )

    bat = sub.add_parser("batch", help="run a directory of scenarios with the safety guards on")
    bat.add_argument("scenarios")
    bat.add_argument("--leg", required=True, choices=LEGS)
    bat.add_argument("--target", default="", help=TARGET_HELP)
    bat.add_argument("--target-label", default="", help=TARGET_LABEL_HELP)
    bat.add_argument("--target-version", default="", help=TARGET_VERSION_HELP)
    bat.add_argument(
        "--dry-run",
        action="store_true",
        help="print what would be held back and every reset, hook and read-back command "
        "that would be used, then stop: nothing is run, called, placed or written",
    )
    _phone_arguments(bat)
    bat.add_argument("--no-record", action="store_true", help="phone: no carrier recording")
    bat.add_argument(
        "--no-audio", action="store_true", help="keep no per-side WAV files (either leg)"
    )
    bat.add_argument(
        "--trace-window",
        type=float,
        default=15.0,
        help="phone: clock-skew seconds around the call's own dial and hang-up times "
        "in which to look for its trace",
    )
    bat.add_argument(
        "--trace-ignore-caller-number",
        action="store_true",
        help="phone: match the trace on the dialled number and time only "
        "(for a line that withholds the caller's number)",
    )
    bat.add_argument(
        "--fail-under",
        type=float,
        default=None,
        help="exit 1 when fewer than this percentage of the calls placed passed",
    )
    bat.add_argument(
        "--min-reached",
        type=_share,
        default=DEFAULT_MIN_REACHED,
        help="the least share of placed calls that must be reached (connected, the agent "
        "spoke) for the threshold to be met; fewer is exit 1. Calls the rig could not place "
        "are exit 2 whatever this says",
    )
    bat.add_argument(
        "--max-unjudged",
        type=_share,
        default=0.1,
        help="with --fail-under: the share of attempted calls that may go unjudged (void, "
        "ungraded, ungradeable, not run) before the threshold is refused (exit 1); the "
        "gate's own default",
    )
    bat.add_argument(
        "--allow-held-back",
        action="store_true",
        help="with --fail-under: judge only the calls that ran when the rig held some planned "
        "calls back. Without it a held-back call means the threshold is not met",
    )
    bat.add_argument("--agent", default="")
    bat.add_argument(
        "--fake-agent",
        default="",
        help="with --leg fake: the scripted agent, as one script file or a directory holding "
        "one per scenario file (default.json for the rest). A rehearsal of the rig only: "
        "its runs are marked and can meet no gate",
    )
    bat.add_argument("--clips", required=True)
    bat.add_argument("--repeats", type=int, default=1)
    bat.add_argument("--max-parallel", type=int, default=1)
    bat.add_argument(
        "--max-calls",
        type=int,
        default=line_guard.DEFAULT_MAX_CALLS,
        help="with --leg phone: the most calls the batch may place, a chain counting one per "
        f"step (default {line_guard.DEFAULT_MAX_CALLS}). Only lowers the cap: a higher number "
        "also needs --allow-many-calls",
    )
    bat.add_argument(
        "--allow-many-calls",
        action="store_true",
        help="with --leg phone: lift the cap on --repeats and on calls in one batch",
    )
    bat.add_argument("--allow-mutating", choices=sorted(ALLOWED), default="none")
    bat.add_argument(
        "--allow-ungradeable",
        action="store_true",
        help="place calls for scenarios that state no expectations; they can only be ungraded",
    )
    bat.add_argument("--out", default="", help="where the runs go (or --resume DIR)")
    bat.add_argument(
        "--resume",
        default="",
        metavar="DIR",
        help="finish an interrupted batch in DIR: place only the calls it has no run for. Refused "
        "(exit 2) if the scenarios or settings are not the ones it began with, or if a chain "
        "was cut off half-way. Every stored call stays as it is. A call that was started but "
        "left no run (the process stopped in flight) may already have rung: it is NOT dialled "
        "again, and is counted as not run (see --redial-unrecorded)",
    )
    bat.add_argument(
        "--redial-unrecorded",
        action="store_true",
        help="with --resume: also dial again the calls that were started but left no run. "
        "They may already have rung, so a real line can ring twice for one planned call",
    )
    bat.add_argument("--env-file", default=None)
    add_region_argument(bat)
    bat.add_argument("--no-trace", action="store_true")
    bat.add_argument("--trace", choices=TRACES, default="elevenlabs", help="where the trace is")
    bat.add_argument(
        "--allow-unverified-clips",
        action="store_true",
        help="play clips whose label no person has confirmed; results are marked "
        "'labels unverified'",
    )
    bat.add_argument(
        "--allow-unknown-provenance",
        action="store_true",
        help="play clips whose manifest does not say if they are real or synthetic; "
        "results are marked 'provenance unknown'",
    )
    bat.add_argument(
        "--allow-missing-consent",
        action="store_true",
        help="play real clips that have no lawful basis or consent record (special-category "
        "data); results say 'consent record missing'. Not implied by --allow-unknown-provenance",
    )
    bat.add_argument(
        "--clips-extra",
        action="append",
        default=[],
        help="a further clip bank directory (for example synthetic stand-ins); its "
        "manifest's provenance column is carried into every result",
    )
    bat.add_argument(
        "--check-requires-command",
        default="",
        help="run per scenario that has a 'requires': exit 1 (unmet) holds the scenario back",
    )
    bat.add_argument("--check-requires-url", default="", help="as for validate")
    bat.add_argument("--check-requires-secret-env", default="")
    bat.add_argument("--check-requires-header", default="X-Synthiq-Secret")
    bat.add_argument("--check-requires-timeout", type=float, default=60.0, help="seconds")
    bat.add_argument(
        "--space-names",
        action="store_true",
        help="wait for the name budget to free up instead of leaving the call unrun",
    )
    bat.add_argument(
        "--name-budget-file",
        default="",
        help="keep the name budget in this file, so batches run one after another share it",
    )
    bat.add_argument(
        "--shuffle",
        action="store_true",
        help="run the scenarios in a random order instead of file name order; the seed is "
        "printed and recorded in the run manifest",
    )
    bat.add_argument("--seed", type=int, default=None, help="the seed for --shuffle")
    bat.add_argument("--only", action="append", default=[], help="run files whose name contains")
    bat.add_argument(
        "--name-budget",
        type=int,
        default=2,
        help="identity checks per name per window, unless the scenario states its own "
        "(identity_budget); 0 switches off",
    )
    bat.add_argument("--name-window", type=float, default=900.0, help="seconds")
    bat.add_argument("--settle", type=float, default=2.0, help="wait before reading a trace")
    bat.add_argument("--before-call", default="", help="command run before each call (reset)")
    bat.add_argument("--after-call", default="", help="command run after each call")
    bat.add_argument(
        "--reset",
        choices=["none", "command", "http"],
        default=None,
        help="how to clean the system under test before a scenario or chain that asks for it; "
        "'none' states it is already clean; left out, those scenarios are not run",
    )
    bat.add_argument("--reset-command", default="", help="exit code 0 means clean")
    bat.add_argument("--reset-url", default="", help="any 2xx answer means clean")
    bat.add_argument("--reset-secret-env", default="", help="variable holding the reset secret")
    bat.add_argument("--reset-header", default="X-Synthiq-Secret")
    bat.add_argument("--reset-timeout", type=float, default=120.0, help="seconds")
    bat.add_argument(
        "--read-back",
        choices=["none", "command", "http"],
        default=None,
        help="how to fetch what the system under test holds after each call; left out or "
        "'none', 'stored' is what the agent's tools were sent and is labelled so",
    )
    bat.add_argument("--read-back-command", default="", help="prints one JSON object")
    bat.add_argument("--read-back-url", default="", help="answers with one JSON object")
    bat.add_argument("--read-back-secret-env", default="", help="variable holding the secret")
    bat.add_argument("--read-back-header", default="X-Synthiq-Secret")
    bat.add_argument("--read-back-timeout", type=float, default=60.0, help="seconds")
    bat.add_argument(
        "--keypad-as-message",
        action="store_true",
        help="socket leg only: send keypad digits as a message marked as keypad input "
        "(no tones are played; not checked against a live agent)",
    )

    reg = sub.add_parser("regrade", help="grade stored runs again; places no calls")
    reg.add_argument("directory")
    reg.add_argument("--scenarios", required=True)
    reg.add_argument("--target", default="", help=TARGET_HELP)
    reg.add_argument("--reread", action="store_true", help="fetch missing or empty traces again")
    reg.add_argument(
        "--reread-all",
        action="store_true",
        help="fetch every trace again, for runs stored by an older version of the reader",
    )
    reg.add_argument("--leg", choices=["elevenlabs-socket", "phone"], default="elevenlabs-socket")
    reg.add_argument("--trace-window", type=float, default=15.0, help="phone: skew seconds")
    reg.add_argument("--agent", default="-")
    reg.add_argument("--trace", choices=TRACES, default="elevenlabs", help="where the trace is")
    reg.add_argument("--env-file", default=None)
    add_region_argument(reg)
    reg.add_argument(
        "--allow-mixed-scenarios",
        action="store_true",
        help="regrade even though the stored runs were made against different versions of "
        "the same scenario file; all of them then answer to the scenarios as they are now",
    )

    base = sub.add_parser("baseline", help="store a batch's pass counts to compare against")
    base.add_argument("directory")
    base.add_argument("--out", required=True)
    base.add_argument(
        "--allow-held-back",
        action="store_true",
        help="make the baseline of the calls that ran when the rig held some planned calls back; "
        "it is recorded in the baseline. Without it a held-back call refuses the baseline",
    )

    cmp_ = sub.add_parser("compare", help="set a batch beside a stored baseline")
    cmp_.add_argument("directory")
    cmp_.add_argument("--baseline", required=True)
    cmp_.add_argument(
        "--fail-on",
        choices=["never", "beyond-noise", "any"],
        default="never",
        help="exit 1 on a regression: only one beyond noise, or any drop at all",
    )
    cmp_.add_argument(
        "--allow-mixed-versions",
        action="store_true",
        help="under --fail-on, do not fail a batch or baseline that spans more than one "
        "agent version, or a known version against a baseline with none",
    )

    gat = sub.add_parser("gate", help="say whether a batch demonstrates a pass rate")
    gat.add_argument("directory")
    gat.add_argument(
        "--require-complete",
        action="store_true",
        help="also fail when completeness is unknown (runs made before plans were recorded). "
        "Without it they are judged on what is there and the line says completeness is unknown",
    )
    gat.add_argument(
        "--allow-mixed-versions",
        action="store_true",
        help="judge calls that reached more than one agent version anyway, each version "
        "on its own: a pass rate over calls to different versions is never given. "
        "Without it the command stops with exit 2",
    )
    gat.add_argument(
        "--allow-mixed-scenarios",
        action="store_true",
        help="judge runs made against different versions of one scenario file anyway",
    )
    gat.add_argument(
        "--allow-held-back",
        action="store_true",
        help="judge only the calls that ran when the rig held some planned calls back. "
        "Without it a held-back call means the claim is not met; the output says when this is used",
    )
    gat.add_argument(
        "--min-reached",
        type=_share,
        default=DEFAULT_MIN_REACHED,
        help="the least share of placed calls that must be reached (connected, the agent "
        "spoke) for the threshold to be met; fewer is exit 1. Calls the rig could not place "
        "are exit 2 whatever this says",
    )
    gat.add_argument("--rate", type=_fraction, default=0.95, help="a fraction: 0.95, not 95")
    gat.add_argument("--confidence", type=_fraction, default=0.95)
    gat.add_argument(
        "--max-unjudged",
        type=_share,
        default=0.1,
        help="the share of attempted calls that may go unjudged (void, ungraded, "
        "ungradeable, not run) before the gate is refused whatever the numbers say",
    )

    pre = sub.add_parser("preflight", help="check a leg is ready, without placing a call")
    pre.add_argument("--leg", required=True, choices=["phone"])
    _phone_arguments(pre)
    pre.add_argument("--env-file", default=None)
    pre.add_argument("--no-trace", action="store_true", help="the calls will not be graded")

    acc = sub.add_parser(
        "acceptance", help="one dated page: what was tested, what passed, what it does not show"
    )
    acc.add_argument("directories", nargs="+")
    acc.add_argument(
        "--claim", type=_fraction, default=0.95, help="the pass rate claimed, a fraction: 0.95"
    )
    acc.add_argument("--confidence", type=_fraction, default=0.95)
    acc.add_argument("--out", required=True, help="the page to write; its data goes beside it")
    acc.add_argument("--title", default="")
    acc.add_argument(
        "--min-reached",
        type=_share,
        default=ACCEPTANCE_MIN_REACHED,
        help="the least share of placed calls that must be reached (connected, the agent "
        "spoke) for the threshold to be met; fewer is exit 1. Calls the rig could not place "
        "are exit 2 whatever this says",
    )
    acc.add_argument(
        "--max-unjudged",
        type=_share,
        default=0.1,
        help="as for gate: the share of attempted calls that may go unjudged",
    )
    acc.add_argument(
        "--allow-mixed-versions",
        action="store_true",
        help="report on calls that reached more than one agent version, each version judged "
        "on its own; the page lists them and says they are not one test. Without it no "
        "report is made (exit 2)",
    )
    acc.add_argument(
        "--allow-mixed-scenarios",
        action="store_true",
        help="report on runs made against different versions of a scenario file; the page "
        "lists the versions and says they are not one test",
    )
    acc.add_argument(
        "--require-complete",
        action="store_true",
        help="also refuse runs whose completeness is unknown (made before plans were recorded). "
        "Without it they are reported with 'completeness unknown' and judged on what is there",
    )
    acc.add_argument(
        "--allow-held-back",
        action="store_true",
        help="judge only the calls that ran when the rig held some planned calls back. "
        "Without it a held-back call means the claim is not met; the output says when this is used",
    )
    acc.add_argument(
        "--allow-no-manifest",
        action="store_true",
        help="report on runs that have no manifest; the page says what could not be recorded",
    )

    val = sub.add_parser("validate", help="check a directory of scenarios, and its clips")
    val.add_argument("scenarios")
    val.add_argument("--clips", default=None)
    val.add_argument(
        "--allow-missing-consent",
        action="store_true",
        help="report real clips with no lawful basis or consent record without failing",
    )
    val.add_argument("--target", default="", help=TARGET_HELP)
    val.add_argument("--env-file", default=None)
    val.add_argument(
        "--strict",
        action="store_true",
        help="exit 1 when any scenario cannot be graded (it states no expectations) or says "
        "nothing of the outcome it proves (`proves`). Without it "
        "that is only a warning, so a freshly captured scenario can still be validated. Only "
        "gradeability is strict: an unverified clip label or an unchecked prerequisite does not "
        "fail it. The CI gate and acceptance apply this check themselves",
    )
    val.add_argument(
        "--check-requires-command",
        default="",
        help="run per file that has a 'requires': exit 0 means met, 1 unmet, else an error",
    )
    val.add_argument(
        "--check-requires-url",
        default="",
        help='asked per file that has a "requires"; answers {"met": true|false, "detail": "..."}',
    )
    val.add_argument("--check-requires-secret-env", default="", help="variable holding the secret")
    val.add_argument("--check-requires-header", default="X-Synthiq-Secret")
    val.add_argument("--check-requires-timeout", type=float, default=60.0, help="seconds")

    card = sub.add_parser("scorecard", help="one HTML page for one or more run directories")
    card.add_argument("directories", nargs="+")
    card.add_argument("--out", required=True, help="the page to write; its data goes beside it")
    card.add_argument(
        "--previous", default="", help="an earlier scorecard page, its .json, or a baseline file"
    )
    card.add_argument("--faults", default="", help='JSON: {"<directory>/<run file>": "<class>"}')
    card.add_argument("--title", default="")
    val.add_argument("--clips-extra", action="append", default=[], help="a further clip bank")

    bank = sub.add_parser("clipbank", help="build a clip bank, or a scenario from a recorded call")
    bank_sub = bank.add_subparsers(dest="clipbank_command", required=True)
    bank_build = bank_sub.add_parser("build")
    bank_build.add_argument("--recordings", required=True)
    bank_build.add_argument("--out", required=True)
    bank_build.add_argument("--pad", type=float, default=0.15)
    from synthiq_caller.consent import PROVENANCES, SOURCE_KINDS

    bank_build.add_argument(
        "--provenance",
        choices=PROVENANCES,
        default="real",
        help="what the recordings are: a person's voice (real) or a made one (synthetic)",
    )
    bank_build.add_argument("--source-kind", choices=SOURCE_KINDS, default="")
    bank_build.add_argument("--speaker-ref", default="", help="opaque id, spk_..., never a name")
    bank_build.add_argument(
        "--lawful-basis", default="", help="Article 6 basis and Article 9 condition"
    )
    bank_build.add_argument("--consent-ref", default="", help="where the consent record is held")
    bank_build.add_argument("--recorded-on", default="", help="YYYY-MM-DD")
    bank_build.add_argument("--retain-until", default="", help="YYYY-MM-DD")
    bank_build.add_argument(
        "--call-fields",
        default="",
        help='JSON {"<call id>": {"speaker_ref": ..., ...}} for fields that differ per call',
    )
    bank_scn = bank_sub.add_parser("scenario")
    bank_scn.add_argument("--clips", required=True)
    bank_scn.add_argument("--call", required=True)

    from synthiq_caller.upload import register as register_upload

    register_upload(sub)
    from synthiq_caller.forget import register as register_forget

    register_forget(sub)
    from synthiq_caller.capture import register as register_capture

    register_capture(sub)  # also adds `ingest`
    from synthiq_caller.onboarding import register as register_onboarding
    from synthiq_caller.reference import register as register_reference

    register_onboarding(sub)  # `init` and `doctor`
    register_reference(sub)

    args = parser.parse_args(argv)
    # Kept for the run manifest. Secrets are never on the command line: they are
    # named by environment variable.
    args.argv_raw = list(argv) if argv is not None else sys.argv[1:]
    utf8_console()
    if args.command in (
        "upload",
        "forget",
        "capture",
        "ingest",
        "init",
        "doctor",
        "reference",
    ):
        return int(args.handler(args))
    if args.command == "report":
        return report(
            args.directory,
            details=not args.summary_only,
            fail_under=args.fail_under,
            min_reached=args.min_reached,
            max_unjudged=args.max_unjudged,
            allow_held_back=args.allow_held_back,
        )
    if args.command == "preflight":
        return _preflight(args)
    if args.command == "batch":
        return _batch(args)
    if args.command == "regrade":
        try:
            manifest.refuse_mixed(
                [args.directory],
                allow=args.allow_mixed_scenarios,
                remedy="Regrading would grade them all against the scenarios as they are now",
            )
        except manifest.MixedScenarios as error:
            print(f"regrade refused: {error}")
            return 2
        require_runs(args.directory, calls_only=True)
        profile = _target(args)
        scenarios, chains = _load_set(args.scenarios, profile, "regrade")
        if not runs_matching(Path(args.directory), scenarios, chains):
            raise NothingToRun(
                f"{args.scenarios}: no scenario or chain file matches any run in "
                f"{args.directory}; nothing was regraded"
            )
        # Every file is read before any is rewritten: a corrupt one stops the command here.
        before = completeness.check(args.directory)
        if before.bad:
            print(
                "warning: regrading grades the calls that are here; it cannot make a call happen."
            )
            for line in before.lines():
                print(f"  {line}")
        if args.reread or args.reread_all:
            reader = _reread_reader(args)
            if reader is not None:
                fetched = asyncio.run(
                    reread_missing_traces(Path(args.directory), reader, every=args.reread_all)
                )
                print(f"traces fetched again: {fetched}")
        changed = regrade(Path(args.directory), scenarios)
        changed += regrade_chains(Path(args.directory), chains)
        manifest.record_regrade(
            args.directory,
            scenarios=manifest.scenario_identity(
                args.scenarios, [file for file, _ in scenarios] + [file for file, _ in chains]
            ),
            changed=changed,
            argv=args.argv_raw,
        )
        print(f"regraded: {changed} run(s) changed")
        return report(args.directory, details=False)
    if args.command == "validate":
        return validate(args)
    if args.command == "scorecard":
        return _scorecard(args)
    if args.command == "baseline":
        require_runs(args.directory)
        shape = completeness.check(args.directory)
        if shape.bad:
            # A baseline of part of a run would make every later compare look like a regression
            # or hide one: it is not written.
            for line in shape.lines():
                print(line)
            print("baseline NOT written: the directory is not what was planned.")
            return 1
        for line in shape.lines():
            print(line)
        held_count = shape.held_back or _blocked_without_plan(args.directory, shape)
        if held_count and not args.allow_held_back:
            # A held-back call did not run (COMPLETENESS.md): a baseline of the rest would leave
            # it out of every later compare, so a regression in it would never be seen.
            print(
                f"baseline NOT written: {held_count} call(s) were HELD BACK and did not run"
                + (f" (of {shape.planned} planned)" if shape.planned else "")
                + ". Fix what held them back and run the batch again, "
                "or pass --allow-held-back to make a baseline of the calls that ran (it is "
                "recorded in the baseline and printed by every compare)."
            )
            return 1
        summary = summarise(args.directory)
        if not _has_graded(
            {k: list(v) for k, v in summary.by_scenario.items()},
            {k: list(v[:2]) for k, v in summary.chains.items()},
        ):
            print(
                "baseline NOT written: no graded call in this directory (every scenario and "
                "chain has 0 graded calls); a baseline "
                "with nothing in it would pass every later compare."
            )
            return 1
        stored = make_baseline(
            summary,
            source=str(args.directory),
            completeness=shape.status,
            held_back=held_count,
        )
        save_baseline(stored, args.out)
        print(f"baseline of {len(stored.scenarios)} scenario(s), {len(stored.chains)} chain(s)")
        return 0
    if args.command == "compare":
        require_runs(args.directory)
        baseline = load_baseline(args.baseline)
        if not Path(args.directory).is_dir():
            print(f"ERROR: {args.directory}: not a directory of runs")
            return 2
        if (
            baseline.completeness == completeness.INCOMPLETE
            or baseline.completeness == completeness.ALTERED
        ):
            print(
                f"ERROR: {args.baseline}: the baseline was made from a directory that was "
                f"{baseline.completeness.upper()}; it is not a baseline. Make it again."
            )
            return 1
        if not _has_graded(baseline.scenarios, baseline.chains):
            print(
                f"ERROR: {args.baseline}: the baseline has no graded call in any scenario or "
                "chain, so there is nothing to compare against; it is not a baseline. Make it "
                "again."
            )
            return 1
        shape = completeness.check(args.directory)
        now = summarise(args.directory)
        changes = compare(baseline, now)
        if baseline.held_back.get("allowed"):
            print(
                f"warning: the baseline was made over a batch with "
                f"{baseline.held_back.get('count')} held-back call(s) (--allow-held-back): those "
                "calls are not in it, so a regression in them is not compared"
            )
        if baseline.completeness in ("", completeness.UNKNOWN):
            print(
                "warning: the baseline's completeness is "
                + (
                    "unknown (made from a directory with no plan)"
                    if baseline.completeness
                    else "not recorded (made before baselines recorded it)"
                )
                + ": it may be made from part of a run"
            )
        print(render_comparison(baseline, changes, now))
        for line in compare_version_lines(baseline, now.versions):
            print(line)
        print()
        for line in shape.lines():
            print(line)
        reasons = comparison_failures(
            changes,
            args.fail_on,
            shape,
            now.versions,
            baseline_versions=baseline.agent_versions,
            allow_mixed_versions=args.allow_mixed_versions,
        )
        for reason in reasons:
            print(f"FAIL ({args.fail_on}): {reason}")
        return 1 if reasons else 0
    if args.command == "clipbank":
        return _clipbank(args)
    if args.command == "acceptance":
        return _acceptance(args)
    if args.command == "gate":
        return _gate(
            args.directory,
            args.rate,
            args.confidence,
            args.max_unjudged,
            allow_mixed=args.allow_mixed_scenarios,
            require_complete=args.require_complete,
            allow_held_back=args.allow_held_back,
            allow_mixed_versions=args.allow_mixed_versions,
            min_reached=args.min_reached,
        )

    # One scenario goes through the same guards as a batch of them.
    if args.repeats < 1:
        raise NothingToRun(f"--repeats {args.repeats} plans no call; no call was placed")
    scenario = load_scenario(args.scenario)
    out = Path(args.out)
    one = [(Path(args.scenario).name, scenario)]
    clip_bank = _bank(args)
    batch_id = manifest.open_for(args, out, Path(args.scenario).parent, one, [], clip_bank)
    result = asyncio.run(
        run_batch(
            one,
            lambda: _build(args),
            clip_bank,
            out,
            batch_id=batch_id,
            repeats=args.repeats,
            allow_mutating=args.allow_mutating,
            allow_ungradeable=args.allow_ungradeable,
            budget=NameBudget(limit=args.name_budget),
            read_trace=not args.no_trace,
            settle_s=2.0,
            allow_unverified_clips=args.allow_unverified_clips,
            allow_unknown_provenance=args.allow_unknown_provenance,
            allow_missing_consent=args.allow_missing_consent,
        )
    )
    manifest.close_batch(
        out,
        batch_id,
        held_back=[
            {"file": b.scenario_file, "repeat": b.repeat, "reason": b.reason}
            for b in result.blocked
        ],
    )
    for held_back in result.blocked:
        print(f"not run: {held_back.reason}")
    return report(str(out))


if __name__ == "__main__":
    sys.exit(main())


# Kept importable for callers that build their own loops.
__all__ = ["RunRecord", "main", "report"]
