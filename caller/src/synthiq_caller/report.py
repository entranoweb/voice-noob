"""Summarise a directory of runs: how often it passed, what was misheard, where it failed."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from synthiq_caller.completeness import Completeness, read_object, read_run
from synthiq_caller.grading import NOT_REACHED, RIG_CONNECT_FAILED, UNSCRIPTED
from synthiq_caller.mutation_watch import describe as describe_writes
from synthiq_caller.mutation_watch import tally as tally_writes
from synthiq_caller.stats import describe, gate, wilson_interval
from synthiq_caller.timing import TimingTally, describe_timing, measure
from synthiq_caller.versions import Key, VersionTally, add_to, key_of
from synthiq_caller.versions import lines as version_lines


@dataclass
class FieldTally:
    answered: int = 0
    stored_correctly: int = 0
    misheard: int = 0
    mis_stored: int = 0
    not_stored: int = 0
    # How many of the stored values were fetched from the system under test,
    # rather than taken from what the agent's tool was sent.
    read_back: int = 0
    # Answers whose clip label no person has confirmed: "said" is itself a guess.
    labels_unverified: int = 0
    # The agent's tool was sent the right value, and nothing confirmed the
    # system kept it. Not counted in ``stored_correctly``.
    sent_correctly: int = 0
    # Answers given by a synthetic voice rather than a recorded caller.
    synthetic: int = 0


@dataclass
class Failure:
    run: str
    scenario: str
    failing_step: str
    checks: list[str]
    # Who the failure is charged to: "agent" or "unknown".
    fault: str = "agent"
    reason: str = ""


@dataclass
class Excluded:
    """A call that was placed and is in neither the passes nor the failures."""

    run: str
    scenario: str
    outcome: str
    fault: str
    reason: str


@dataclass
class Unscripted:
    """A call the scenario could not follow: the agent's own words it had no answer to."""

    run: str
    scenario: str
    words: list[str]


# The share of attempted calls that may not be reached before every summary says so loudly.
NOT_REACHED_WARN = 0.2
# The least share of placed calls that must be reached (connected, the agent spoke) for a gate
# to be met. A not-reached call is in no graded count, so without this a batch that was mostly
# dead air could meet a pass rate on the few calls that were answered. ``gate`` and
# ``--fail-under`` default to the complement of the warning share above; ``acceptance``, which
# makes a claim about every call placed, defaults to all of them.
DEFAULT_MIN_REACHED = 1 - NOT_REACHED_WARN
ACCEPTANCE_MIN_REACHED = 1.0
# Float slack for "8 of 10 is exactly 0.8".
_SHARE_SLACK = 1e-9


def reached_short(reached: int, placed: int, min_reached: float) -> str:
    """Why too few calls were reached, or "" when enough were (also when nothing was placed)."""
    if placed <= 0 or reached / placed >= min_reached - _SHARE_SLACK:
        return ""
    return (
        f"only {reached} of {placed} calls were reached ({reached / placed:.0%}), fewer than "
        f"the {min_reached:.0%} required (--min-reached): the rest never connected or the "
        "agent never spoke, so the pass rate describes the minority that were answered"
    )


@dataclass
class Summary:
    runs: int = 0
    passed: int = 0
    failed: int = 0
    ungraded: int = 0
    # Spoiled by the test rig: not a mark against the agent, and not a pass.
    void: int = 0
    # The call never connected, or connected and the agent never spoke. In neither the graded
    # count nor the passed count; ``runs`` includes them. Its own class, not "ungraded".
    not_reached: int = 0
    # Why each was not reached ("never connected", "agent never spoke"), and the placed list.
    not_reached_causes: dict[str, int] = field(default_factory=dict)
    not_reached_calls: list[Excluded] = field(default_factory=list)
    # name -> calls of that scenario that were not reached.
    not_reached_by_scenario: dict[str, int] = field(default_factory=dict)
    # Calls the rig could not place or connect (void, cause "rig could not place the call").
    # Not "the line rang and nobody spoke": a gate cannot run over these (exit 2).
    rig_failed: int = 0
    # The agent asked something the scenario has no answer to: never a pass, never a re-run.
    unscripted: int = 0
    unscripted_calls: list[Unscripted] = field(default_factory=list)
    # Calls in which a synthetic voice gave at least one answer.
    synthetic_calls: int = 0
    # Calls that played a clip whose manifest did not say where it came from.
    provenance_unknown_calls: int = 0
    # Calls that played a clip with no lawful basis or consent record, allowed for the run.
    consent_missing_calls: int = 0
    # Calls that played a clip that has since been removed (``forget``).
    removed_clip_calls: int = 0
    # Cannot be judged as the scenario stands (see ``grading.py``).
    ungradeable: int = 0
    # Failures by who they are charged to.
    faults: dict[str, int] = field(default_factory=dict)
    # Every placed call left out of "of graded", with its reason.
    excluded: list[Excluded] = field(default_factory=list)
    by_scenario: dict[str, list[int]] = field(default_factory=dict)  # name -> [passed, graded]
    # name -> [passed, placed and not void]. A call that could not be graded is
    # in the second number and not the first: it shows nothing, so it counts against.
    by_scenario_placed: dict[str, list[int]] = field(default_factory=dict)
    # Calls placed against a scripted stand-in for the agent (``--leg fake``).
    rehearsals: int = 0
    fields: dict[str, FieldTally] = field(default_factory=dict)
    failures: list[Failure] = field(default_factory=list)
    blocked: list[dict[str, Any]] = field(default_factory=list)
    # Chains graded as one unit: name -> [passed, graded, proved nothing].
    chains: dict[str, list[int]] = field(default_factory=dict)
    chain_failures: list[str] = field(default_factory=list)
    # How many calls went over each kind of line (socket, phone), when the run says.
    legs: dict[str, int] = field(default_factory=dict)
    # Why calls could not be graded, when the run says (a trace that was not found).
    ungraded_reasons: dict[str, int] = field(default_factory=dict)
    # Response time, re-asks and call length over every call placed (``timing.py``).
    timing: TimingTally = field(default_factory=TimingTally)
    # Undeclared-write watch over read-only scenarios (``mutation_watch.tally``).
    writes: dict[str, int] = field(default_factory=dict)
    # Calls by the agent version each one reached (``versions.py``); unknown is a group.
    versions: dict[Key, VersionTally] = field(default_factory=dict)

    @property
    def reached(self) -> int:
        """Calls that connected and in which the agent spoke: placed, less those not reached."""
        return self.runs - self.not_reached

    @property
    def graded(self) -> int:
        """Calls with a verdict on the agent: passed and failed."""
        return self.passed + self.failed

    def unscripted_words(self) -> dict[str, list[str]]:
        """The agent's words the scenario had no answer to, per scenario, in call order."""
        found: dict[str, list[str]] = {}
        for call in self.unscripted_calls:
            words = found.setdefault(call.scenario, [])
            words += [w for w in call.words if w not in words]
        return found


def three_counts(summary: Summary) -> str:
    """Reached, graded, passed on one line, with the not-reached count always shown."""
    return (
        f"{summary.reached} reached of {summary.runs} attempted "
        f"({summary.not_reached} not reached), {summary.graded} graded, {summary.passed} passed"
    )


def failing_step(payload: dict[str, Any]) -> str:
    """Where a failed call stopped, in the agent's own terms when the trace has them."""
    trace = payload.get("trace") or {}
    path = trace.get("step_path") or []
    refused = [c for c in trace.get("tool_calls") or [] if not c.get("ok", True)]
    if refused:
        last = refused[-1]
        return f"tool {last.get('name', '?')} refused at step {last.get('step_id') or '?'}"
    agent = [e for e in payload["record"].get("timeline", []) if e.get("kind") == "agent"]
    last_line = str(agent[-1].get("text", ""))[:90] if agent else ""
    if path:
        return f"step {path[-1]}: {last_line!r}"
    return f"last agent line: {last_line!r}" if last_line else payload["record"].get("ended", "")


def ungraded_reason(payload: dict[str, Any]) -> str:
    """Why a call has no verdict, in a few words."""
    error = str(payload.get("trace_error") or "")
    if "trace not found" in error:
        return "trace not found"
    if payload.get("trace") is None:
        return "no trace" + (" (could not be read)" if error else "")
    return "nothing to check, or the system was not read back"


def rig_failed_line(rig_failed: int, placed: int) -> str:
    return (
        f"could not run: the rig could not place {rig_failed} of {placed} call(s) (no public "
        "address, a number it may not dial, no credentials, or the carrier refused the request). "
        "That is not a call that rang out; no gate is judged over it (exit 2). Fix the rig and "
        "run those calls again."
    )


def fail_under_exit(
    summary: Summary,
    fail_under: float | None,
    completeness: Completeness | None = None,
    min_reached: float = DEFAULT_MIN_REACHED,
    max_unjudged: float = 0.1,
    allow_held_back: bool = False,
) -> tuple[int, str]:
    """An exit code for a pipeline: 1 when the pass rate is under ``fail_under`` percent.

    A plain threshold, not a demonstration of a rate (that is the ``gate``
    command). The rate is passed calls over every call counted: every call
    placed, less those the rig itself spoiled (void, to be re-run) and those never reached
    (the call did not connect, or the agent never spoke). A call that
    could not be graded counts against it: a batch must not clear the threshold
    by losing its traces. With nothing counted there is nothing to clear it with.
    """
    if fail_under is None:
        return 0, ""
    if summary.rig_failed:
        return 2, rig_failed_line(summary.rig_failed, summary.runs)
    if completeness is not None and completeness.bad:
        return 1, (
            f"threshold: NOT met: the directory is {completeness.status.upper()}; the calls "
            "that are here do not stand for the calls that were planned"
        )
    if summary.rehearsals:
        return 1, (
            f"threshold: NOT met: {summary.rehearsals} call(s) are rehearsals against a "
            "scripted stand-in, not an agent"
        )
    short = reached_short(summary.reached, summary.runs, min_reached)
    if short:
        return 1, f"threshold: NOT met: {short}"
    counted_now = summary.runs - summary.void - summary.not_reached
    held = completeness.held_back if completeness is not None else 0
    # The refusals ``gate`` has: calls the rig held back, and too large a share unjudged.
    refusals = held_back_refusal(held, allow_held_back) + unjudged_refusal(
        unjudged_share(summary, held), max_unjudged, counted_now
    )
    if refusals:
        return 1, "threshold: NOT met: " + "; ".join(refusals)
    counted = summary.runs - summary.void - summary.not_reached
    gone = [
        f"{n} {what} left out"
        for n, what in ((summary.void, "void"), (summary.not_reached, "not reached"))
        if n
    ]
    left_out = f" ({', '.join(gone)})" if gone else ""
    if summary.runs and summary.not_reached / summary.runs > NOT_REACHED_WARN:
        # The exit code is not changed by it, but a pass is never silent about it.
        left_out += (
            f"; warning: {summary.not_reached} of {summary.runs} calls were not reached "
            f"({summary.not_reached / summary.runs:.0%}, more than {NOT_REACHED_WARN:.0%}): "
            "find out why before trusting the rate"
        )
    if counted <= 0:
        return 1, (
            f"threshold: no calls to count{left_out}, so {fail_under:g}% cannot be shown "
            "(not enough calls)"
        )
    rate = 100.0 * summary.passed / counted
    verdict = "met" if rate >= fail_under else "NOT met"
    return (
        0 if rate >= fail_under else 1,
        f"threshold: {summary.passed} of {counted} calls passed ({rate:.1f}%){left_out}; "
        f"{fail_under:g}% required: {verdict}",
    )


def summarise(directory: str | Path, only: Key | None = None) -> Summary:
    """The runs of a directory; with ``only``, just those that reached that version group.

    A group's own summary leaves out chains and the not-run list, which belong to
    the batch and not to one version.
    """
    root = Path(directory)
    summary = Summary()
    stored: list[dict[str, Any]] = []
    for path in sorted(root.glob("run-*.json")):
        payload = read_run(path)
        if only is not None and key_of(payload) != only:
            continue
        stored.append(payload)
        add_to(summary.versions, payload)
        graded = payload["grade"]
        outcome = graded["outcome"]
        summary.runs += 1
        summary.timing.add(measure(payload))
        name = graded["scenario"]
        tally = summary.by_scenario.setdefault(name, [0, 0])
        if outcome != NOT_REACHED:
            # A scenario whose every call was not reached was never put to the agent: it is
            # not a scenario placed, so it is not in the by-scenario reading at all.
            placed = summary.by_scenario_placed.setdefault(name, [0, 0])
            if outcome != "void":
                placed[1] += 1
            if outcome == "passed":
                placed[0] += 1
        if payload.get("rehearsal"):
            summary.rehearsals += 1
        if payload.get("leg"):
            summary.legs[payload["leg"]] = summary.legs.get(payload["leg"], 0) + 1
        if outcome == NOT_REACHED:
            # Neither a pass nor a failure and in no denominator; counted, with its reason.
            cause = str(graded.get("cause") or "") or "not recorded"
            summary.not_reached += 1
            summary.not_reached_causes[cause] = summary.not_reached_causes.get(cause, 0) + 1
            summary.not_reached_by_scenario[name] = summary.not_reached_by_scenario.get(name, 0) + 1
            summary.not_reached_calls.append(
                Excluded(
                    run=path.name,
                    scenario=name,
                    outcome=outcome,
                    fault="",
                    reason=str(graded.get("reason") or cause),
                )
            )
        elif outcome in ("passed", "failed"):
            tally[1] += 1
            if outcome == "passed":
                summary.passed += 1
                tally[0] += 1
            else:
                summary.failed += 1
                said = [str(w) for w in graded.get("unscripted") or []]
                if said:
                    # Charged to the agent, but the scenario still had no answer to this.
                    summary.unscripted_calls.append(Unscripted(path.name, name, said))
                fault = graded.get("fault") or "agent"
                summary.faults[fault] = summary.faults.get(fault, 0) + 1
                summary.failures.append(
                    Failure(
                        run=path.name,
                        scenario=name,
                        failing_step=failing_step(payload),
                        checks=[c["what"] for c in graded["checks"] if not c["passed"]],
                        fault=fault,
                        reason=graded.get("reason", ""),
                    )
                )
        else:
            if outcome == UNSCRIPTED:
                summary.unscripted += 1
                words = [str(w) for w in graded.get("unscripted") or []]
                summary.unscripted_calls.append(Unscripted(path.name, name, words))
            elif outcome == "void":
                summary.void += 1
                if graded.get("cause") == RIG_CONNECT_FAILED:
                    summary.rig_failed += 1
            elif outcome == "ungradeable":
                summary.ungradeable += 1
            else:
                summary.ungraded += 1
                why = ungraded_reason(payload)
                summary.ungraded_reasons[why] = summary.ungraded_reasons.get(why, 0) + 1
            reason = graded.get("reason", "") or "no trace, or nothing asked of the call"
            if outcome == "ungraded" and "trace not found" in str(payload.get("trace_error")):
                # A phone call whose trace could not be matched: say so, in its own words.
                reason = str(payload["trace_error"])
            summary.excluded.append(
                Excluded(
                    run=path.name,
                    scenario=name,
                    outcome=outcome,
                    fault=graded.get("fault", ""),
                    reason=reason,
                )
            )
        for row in graded["fields"]:
            field_tally = summary.fields.setdefault(row["field"], FieldTally())
            field_tally.answered += 1
            if row["stored_matches"] and row.get("stored_source") == "tool call":
                field_tally.sent_correctly += 1
            elif row["stored_matches"]:
                field_tally.stored_correctly += 1
            elif row["stored"] is None:
                field_tally.not_stored += 1
            else:
                field_tally.mis_stored += 1
            if row["heard_matches"] is False:
                field_tally.misheard += 1
            if row.get("stored_source") == "read back":
                field_tally.read_back += 1
            if row.get("labels_unverified"):
                field_tally.labels_unverified += 1
            if row.get("synthetic"):
                field_tally.synthetic += 1
        if payload.get("synthetic_clips"):
            summary.synthetic_calls += 1
        if payload.get("provenance_unknown"):
            summary.provenance_unknown_calls += 1
        if payload.get("consent_missing"):
            summary.consent_missing_calls += 1
        if payload.get("clips_removed"):
            summary.removed_clip_calls += 1
    summary.writes = tally_writes(stored)
    for path in sorted(root.glob("chain-*.json")) if only is None else []:
        chain = read_object(path)
        chain_tally = summary.chains.setdefault(chain["chain"], [0, 0, 0])
        if chain["outcome"] == "passed":
            chain_tally[0] += 1
            chain_tally[1] += 1
        elif chain["outcome"] == "failed":
            chain_tally[1] += 1
            failed = next((c["id"] for c in chain["calls"] if c["outcome"] == "failed"), "?")
            summary.chain_failures.append(f"{path.name}  {chain['chain']}: call '{failed}' failed")
        else:
            chain_tally[2] += 1
    batch = root / "batch.json"
    if batch.exists() and only is None:
        summary.blocked = list(read_object(batch).get("blocked", []))
    return summary


def scenario_level(summary: Summary) -> tuple[int, int, int]:
    """(scenarios passing every call placed, passing at least one, scenarios placed).

    A scenario passes only when every one of its calls passed, calls the rig
    itself spoiled aside. A call that was placed and could not be graded counts
    against its scenario: one pass beside two ungraded calls shows one call, not
    a scenario. A scenario with nothing but void calls is in the total and not
    among the passes.
    """
    placed = list(summary.by_scenario_placed.values())
    return (
        sum(t > 0 and p == t for p, t in placed),
        sum(p > 0 for p, _ in placed),
        len(placed),
    )


@dataclass
class GateReading:
    """A set of calls judged against a claimed pass rate (see ``gate_reading``)."""

    rate: float
    confidence: float
    max_unjudged: float
    passed: int
    # Placed and not void: what the by-call reading is out of.
    counted: int
    met_calls: bool
    shown_calls: float
    by_call: str
    # Scenarios that passed every call placed, and scenarios placed.
    every: int
    scenarios: int
    met_scenarios: bool
    shown_scenarios: float
    by_scenario: str
    attempted: int
    placed: int
    not_run: int
    unjudged: int
    share: float
    void: int
    ungraded: int
    ungradeable: int
    # Calls the rig could not place (a gate cannot run over them: exit 2), and the least share of
    # placed calls that must be reached.
    rig_failed: int = 0
    min_reached: float = DEFAULT_MIN_REACHED
    # Calls that never connected or in which the agent never spoke: in neither ``counted`` nor
    # ``unjudged``, and always shown. ``reached`` is the placed calls less these.
    not_reached: int = 0
    reached: int = 0
    # The agent asked what the scenario had no answer to: counted against, never a pass.
    unscripted: int = 0
    # Not a refusal: things the reader must see beside a verdict, whatever it is.
    warnings: list[str] = field(default_factory=list)
    # Why the gate is refused whatever the numbers say (empty when it is not).
    refused: list[str] = field(default_factory=list)
    # Planned calls the rig chose not to place, and whether the claim was told to go on anyway.
    held_back: int = 0
    held_back_allowed: bool = False

    @property
    def not_enough(self) -> bool:
        """No reached call was judged: nothing can be claimed, whatever the thresholds say."""
        return self.scenarios == 0 or self.counted <= 0

    @property
    def met(self) -> bool:
        """The claim is demonstrated: by scenario, and nothing refuses it."""
        return self.met_scenarios and not self.refused and not self.not_enough

    @property
    def could_not_run(self) -> bool:
        """The rig could not place some call: no verdict of any kind, exit 2."""
        return self.rig_failed > 0

    @property
    def not_reached_share(self) -> float:
        return self.not_reached / self.attempted if self.attempted else 0.0


def held_back_refusal(held_back: int, allow_held_back: bool) -> list[str]:
    """The refusal for planned calls the rig held back, shared by ``gate`` and ``--fail-under``."""
    if held_back and not allow_held_back:
        return [
            f"{held_back} planned call(s) were held back and did not run: the claim is about "
            "every planned call (--allow-held-back judges only the calls that ran)"
        ]
    return []


def unjudged_refusal(share: float, max_unjudged: float, counted: int) -> list[str]:
    """The refusal for too large a share left unjudged, shared by ``gate`` and ``--fail-under``."""
    if share > max_unjudged and counted > 0:
        return [
            f"{share:.0%} of what was attempted was not judged, more than the "
            f"{max_unjudged:.0%} allowed (--max-unjudged); the numbers above describe only "
            "the part that was"
        ]
    return []


def unjudged_share(summary: Summary, held_back: int) -> float:
    """Unjudged calls (void, ungraded, ungradeable, unscripted, not run) over the reached."""
    not_run = max(len(summary.blocked), held_back)
    unjudged = summary.void + summary.ungraded + summary.ungradeable + summary.unscripted + not_run
    reachable = summary.runs + not_run - summary.not_reached
    return unjudged / reachable if reachable > 0 else 1.0


def gate_reading(
    summary: Summary,
    rate: float,
    confidence: float,
    max_unjudged: float = 0.1,
    completeness: Completeness | None = None,
    allow_held_back: bool = False,
    min_reached: float = DEFAULT_MIN_REACHED,
) -> GateReading:
    """Judge a summary against a claimed pass rate.

    Two readings. By call, every placed call that is not void counts and
    anything not passed counts against. By scenario, a scenario counts once and
    passes only if every one of its calls passed: the reading that does not
    treat repeats of the same audio as independent evidence, and the one that
    decides. A call that was placed and could not be graded counts against in
    both.

    Void calls and calls that were never placed are in neither reading, so a
    batch could meet the numbers on the part of itself that happened to run.
    ``max_unjudged`` is the share of what was attempted that may go unjudged
    (void, ungraded, ungradeable, not run) before the gate is refused whatever
    the numbers say. A rehearsal against a scripted agent never meets a gate.
    """
    counted = summary.runs - summary.void - summary.not_reached
    met_calls, shown_calls, by_call = gate(summary.passed, counted, rate, confidence)
    every, _, scenarios = scenario_level(summary)
    met, shown, by_scenario = gate(every, scenarios, rate, confidence)
    held_back = completeness.held_back if completeness is not None else 0
    # batch.json and the plan are two records of the same thing; the larger is the one that
    # does not let a call go unmentioned.
    not_run = max(len(summary.blocked), held_back)
    unjudged = summary.void + summary.ungraded + summary.ungradeable + summary.unscripted + not_run
    attempted = summary.runs + not_run
    # Not-reached calls are not "unjudged": nothing of the agent's was there to judge. The
    # share is of the calls that were reached, so a batch cannot hide a rig problem behind
    # calls that never connected, nor be refused for them twice.
    reachable = attempted - summary.not_reached
    share = unjudged / reachable if reachable > 0 else 1.0
    refused = []
    warnings = []
    if completeness is not None and completeness.bad:
        # The counts include files that are not the planned calls (copies, extras), so no
        # reading of them is shown as met or not met.
        by_call = by_scenario = f"not judged: the directory is {completeness.status.upper()}"
        met_calls = met = False
        # The numbers describe the calls that are here, not the calls that were planned.
        refused.append(
            f"the directory is {completeness.status.upper()} ("
            + "; ".join(completeness.problems[:2])
            + "): the calls here are not the calls that were planned"
        )
    refused.extend(held_back_refusal(held_back, allow_held_back))
    if summary.rehearsals:
        refused.append(
            f"{summary.rehearsals} call(s) are rehearsals against a scripted stand-in, not an agent"
        )
    if counted <= 0 and summary.runs:
        # Nothing was left to judge: every call was reached by nobody (not reached) or spoiled
        # by the rig (void). No count of failures is meaningful, so none is printed.
        if summary.reached == 0:
            by_call = by_scenario = f"not enough calls: none of {summary.runs} calls were reached"
        else:
            by_call = by_scenario = (
                f"not enough calls: none of {summary.runs} calls was left to judge "
                f"({summary.void} void, {summary.not_reached} not reached)"
            )
        met_calls = met = False
    if summary.not_reached:
        total = summary.not_reached / attempted if attempted else 0.0
        note = (
            f"{summary.not_reached} of {attempted} attempted call(s) were not reached "
            f"({total:.0%}): they are in no pass count and no graded count, so this claim is "
            f"about the {summary.reached} that were reached only"
        )
        if total > NOT_REACHED_WARN:
            note += (
                f"; that is more than {NOT_REACHED_WARN:.0%} of the batch, so find out why "
                "calls are not connecting before trusting the rest"
            )
        warnings.append(note)
    short = reached_short(summary.reached, summary.runs, min_reached)
    if short and summary.reached:
        # (None reached is said, once, as "not enough calls".)
        refused.append(short)
    refused.extend(unjudged_refusal(share, max_unjudged, counted))
    return GateReading(
        rate=rate,
        confidence=confidence,
        max_unjudged=max_unjudged,
        passed=summary.passed,
        counted=counted,
        met_calls=met_calls,
        shown_calls=shown_calls,
        by_call=by_call,
        every=every,
        scenarios=scenarios,
        met_scenarios=met,
        shown_scenarios=shown,
        by_scenario=by_scenario,
        attempted=attempted,
        placed=summary.runs,
        not_run=not_run,
        unjudged=unjudged,
        share=share,
        void=summary.void,
        ungraded=summary.ungraded,
        ungradeable=summary.ungradeable,
        not_reached=summary.not_reached,
        reached=summary.reached,
        unscripted=summary.unscripted,
        rig_failed=summary.rig_failed,
        min_reached=min_reached,
        warnings=warnings,
        refused=refused,
        held_back=held_back,
        held_back_allowed=allow_held_back,
    )


def render(summary: Summary, labels: list[str] | None = None) -> str:
    graded = summary.passed + summary.failed
    lines = []
    if summary.rehearsals:
        lines.append(
            f"REHEARSAL: {summary.rehearsals} of {summary.runs} call(s) were placed against a "
            "scripted stand-in, not an agent. They show that the rig runs; they show nothing "
            "about any agent."
        )
    lines += [
        f"calls: {summary.runs}",
        f"reached {summary.reached}, graded {graded}, passed {summary.passed}  "
        f"(not reached {summary.not_reached}, never counted as passed or in graded; "
        f"rig could not place {summary.rig_failed})",
        f"passed: {describe(summary.passed, graded)}",
        f"  of graded:    {describe(summary.passed, graded)}",
        f"  of attempted: {describe(summary.passed, summary.runs)}",
    ]
    if summary.not_reached:
        lines.append(f"  of reached:   {describe(summary.passed, summary.reached)}")
    every, some, scenarios = scenario_level(summary)
    if scenarios:
        low, high = wilson_interval(every, scenarios)
        lines.append(
            f"  by scenario:  {every} of {scenarios} scenarios passed every call placed "
            f"({every / scenarios:.0%}; 95% interval {low:.0%} to {high:.0%}); "
            f"{some} passed at least once"
        )
        if graded > scenarios:
            lines.append(
                "  Repeats of one scenario replay the same audio and are not independent "
                "calls, so the 'of graded' interval is too narrow. The honest interval is "
                "the one by scenario."
            )
    if summary.failed:
        charged = ", ".join(f"{who} {count}" for who, count in sorted(summary.faults.items()))
        lines.append(f"failed: {summary.failed} (charged to: {charged})")
    if summary.not_reached:
        causes = ", ".join(f"{why} {n}" for why, n in sorted(summary.not_reached_causes.items()))
        lines.append(
            f"NOT REACHED: {summary.not_reached} of {summary.runs} ({causes}). No verdict on "
            "the agent: not passed, not failed, not in 'of graded'."
        )
        for left in summary.not_reached_calls:
            lines.append(f"  {left.run}  {left.scenario}: {left.reason}")
    if summary.unscripted_calls:
        lines.append(
            f"UNSCRIPTED QUESTIONS: {len(summary.unscripted_calls)} call(s) ({summary.unscripted} "
            "graded unscripted; the rest failed on a check). The agent asked something the "
            "scenario has no answer to. Not a pass, and re-running will not help: fix the "
            "scenario. The agent's words, per scenario:"
        )
        for scenario_name, said in sorted(summary.unscripted_words().items()):
            lines.append(f"  {scenario_name}:")
            lines += [f"    {words!r}" for words in said]
    if summary.excluded:
        lines.append(
            f"left out of 'of graded': {len(summary.excluded)} "
            f"(void {summary.void}, ungradeable {summary.ungradeable}, "
            f"ungraded {summary.ungraded}, unscripted {summary.unscripted})"
        )
        for left in summary.excluded:
            charged = f", fault {left.fault}" if left.fault else ""
            lines.append(f"  {left.run}  {left.scenario}: {left.outcome}{charged}: {left.reason}")
    if summary.legs:
        lines.append(
            "by line: " + ", ".join(f"{name} {n}" for name, n in sorted(summary.legs.items()))
        )

    lines += version_lines(summary.versions, labels)
    lines.append("")
    lines += describe_timing(summary.timing.to_json())
    lines += describe_writes(summary.writes)
    lines.append("\nper scenario")
    for name, (passed, total) in sorted(summary.by_scenario.items()):
        lost = summary.not_reached_by_scenario.get(name, 0)
        note = f"  [{lost} not reached]" if lost else ""
        lines.append(f"  {describe(passed, total):<52} {name}{note}")

    if summary.fields:
        lines.append("\nsaid, heard, stored (per field, all calls)")
        lines.append(
            f"  {'field':<14} {'answered':>8} {'stored ok':>10} {'misheard':>9} "
            f"{'mis-stored':>11} {'not stored':>11} {'read back':>10} {'unverified':>11} "
            f"{'sent, unconfirmed':>18} {'synthetic':>10}"
        )
        for name, t in sorted(summary.fields.items()):
            lines.append(
                f"  {name:<14} {t.answered:>8} {t.stored_correctly:>10} {t.misheard:>9} "
                f"{t.mis_stored:>11} {t.not_stored:>11} {t.read_back:>10} "
                f"{t.labels_unverified:>11} {t.sent_correctly:>18} {t.synthetic:>10}"
            )
        sent = sum(t.sent_correctly for t in summary.fields.values())
        if sent:
            lines.append(
                f"  'stored ok' counts only values read back from the system. In {sent} "
                "answer(s) the right value was sent to a tool and nothing confirmed it was "
                "kept: sent, not confirmed stored."
            )
        if summary.synthetic_calls:
            lines.append(
                f"  synthetic voice: {summary.synthetic_calls} call(s) played a synthetic clip "
                "where no recording of a real caller exists; those answers say nothing about "
                "how the agent hears real people"
            )
        if summary.provenance_unknown_calls:
            lines.append(
                f"  provenance unknown: {summary.provenance_unknown_calls} call(s) played a clip "
                "whose manifest does not say if it is a real recording or a synthetic voice, "
                "or on what basis it is held"
            )
        if summary.consent_missing_calls:
            lines.append(
                f"  consent record missing: {summary.consent_missing_calls} call(s) played a clip "
                "with no lawful basis or consent record, allowed for the run"
            )
        if summary.removed_clip_calls:
            lines.append(
                f"  clips removed: {summary.removed_clip_calls} call(s) played a clip that has "
                "since been removed with 'forget'; the call stands as it was graded, the audio "
                "is gone and the call cannot be played again"
            )
        doubtful = sum(t.labels_unverified for t in summary.fields.values())
        if doubtful:
            lines.append(
                f"  labels unverified: in {doubtful} answer(s) 'said' is a recogniser's reading "
                "of the clip that no person has confirmed; a match or a mismatch there may "
                "be the label's doing"
            )
        stored = sum(t.answered - t.not_stored for t in summary.fields.values())
        fetched = sum(t.read_back for t in summary.fields.values())
        lines.append(
            f"  'stored' was read back from the system in {fetched} of {stored} cases; "
            "the rest is what the agent's tool was sent"
        )

    if summary.chains:
        lines.append("\nchains (each graded as one unit)")
        for name, (passed, total, unproven) in sorted(summary.chains.items()):
            note = f"  [{unproven} proved nothing: not run or ungraded]" if unproven else ""
            lines.append(f"  {describe(passed, total):<52} {name}{note}")
        for chain_failure in summary.chain_failures:
            lines.append(f"    {chain_failure}")

    if summary.failures:
        lines.append("\nfailures")
        for failure in summary.failures:
            lines.append(f"  {failure.run}  {failure.scenario}  [fault: {failure.fault}]")
            if failure.reason:
                lines.append(f"    {failure.reason}")
            lines.append(f"    stopped at: {failure.failing_step}")
            for check in failure.checks:
                lines.append(f"    failed check: {check}")

    if summary.blocked:
        lines.append(f"\nnot run: {len(summary.blocked)}")
        reasons: dict[str, int] = {}
        for item in summary.blocked:
            key = f"{item['scenario_file']}: {item['reason']}"
            reasons[key] = reasons.get(key, 0) + 1
        for key, count in sorted(reasons.items()):
            lines.append(f"  x{count}  {key}")
    return "\n".join(lines)
