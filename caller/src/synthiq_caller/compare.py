"""A batch against a stored baseline: what got worse, and whether it is more than noise.

A baseline is the pass counts of one batch, per scenario and per chain, kept as
a small JSON file. ``compare`` sets a later batch beside it.

Small batches are noisy: 2 of 3 after 3 of 3 is one call's difference. So every
change is given with the Wilson interval of both rates, and a drop is called
**beyond noise** only when the two intervals do not overlap. That test is
cautious: with few repeats it will call most drops "within noise", which is the
honest answer, and the cure is more repeats.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synthiq_caller.completeness import Completeness, read_object
from synthiq_caller.jsonio import write_json
from synthiq_caller.report import Summary
from synthiq_caller.stats import wilson_interval
from synthiq_caller.versions import VersionTally

# 2: what counts as graded changed (unanswered, early-ended and time-limit
# calls are now failures; void and ungradeable calls are left out). A baseline
# made under the old rule is not comparable and must be made again.
VERSION = 2


@dataclass
class Baseline:
    created: str
    source: str
    # name -> [passed, graded]; ungraded, not-run and not-reached calls are in neither number.
    scenarios: dict[str, list[int]] = field(default_factory=dict)
    chains: dict[str, list[int]] = field(default_factory=dict)
    version: int = VERSION
    # What the directory this was made from was: complete, unknown, ... (empty: not recorded).
    completeness: str = ""
    # {"allowed": True, "count": n} when it was made over calls the rig held back, with
    # --allow-held-back; empty otherwise.
    held_back: dict[str, Any] = field(default_factory=dict)
    # Calls that never connected, or in which the agent never spoke. They are in no scenario's
    # numbers above, so this is the only place a baseline says how much of its batch that was.
    # None: a baseline made before the class existed did not record it (it is not zero).
    not_reached: int | None = None
    # The agent versions the calls reached (``versions.py``), one entry per group; empty
    # for a baseline made before they were kept.
    agent_versions: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def make_baseline(
    summary: Summary, source: str = "", completeness: str = "", held_back: int = 0
) -> Baseline:
    return Baseline(
        agent_versions=[summary.versions[k].to_json() for k in sorted(summary.versions)],
        completeness=completeness,
        held_back={"allowed": True, "count": held_back} if held_back else {},
        created=datetime.now(UTC).isoformat(timespec="seconds"),
        source=source,
        not_reached=summary.not_reached,
        scenarios={name: [p, t] for name, (p, t) in summary.by_scenario.items()},
        chains={name: [tally[0], tally[1]] for name, tally in summary.chains.items()},
    )


def save_baseline(baseline: Baseline, path: str | Path) -> None:
    write_json(Path(path), baseline.to_json())


def _count_or_none(value: Any) -> int | None:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else None


def load_baseline(path: str | Path) -> Baseline:
    data = read_object(Path(path))
    if data.get("version") != VERSION:
        raise ValueError(
            f"baseline version {data.get('version')!r} is not {VERSION}: it was made under an "
            "older grading rule and cannot be compared; make the baseline again"
        )
    return Baseline(
        created=str(data.get("created", "")),
        source=str(data.get("source", "")),
        completeness=str(data.get("completeness", "")),
        held_back=dict(data.get("held_back") or {}),
        not_reached=_count_or_none(data.get("not_reached")),
        agent_versions=[v for v in data.get("agent_versions") or [] if isinstance(v, dict)],
        scenarios={str(k): [int(v[0]), int(v[1])] for k, v in data.get("scenarios", {}).items()},
        chains={str(k): [int(v[0]), int(v[1])] for k, v in data.get("chains", {}).items()},
    )


@dataclass
class Change:
    kind: str  # "scenario" or "chain"
    name: str
    before: tuple[int, int] | None
    after: tuple[int, int] | None
    # "regressed", "regressed (within noise)", "regressed (no graded calls now)",
    # "improved", "improved (within noise)", "same", "new", "missing" or
    # "no graded calls"
    verdict: str

    @property
    def regressed(self) -> bool:
        return self.verdict.startswith("regressed")

    @property
    def beyond_noise(self) -> bool:
        return self.verdict == "regressed"


def _judge(before: tuple[int, int] | None, after: tuple[int, int] | None) -> str:
    if before is None:
        return "new"
    if after is None:
        return "missing"
    if before[1] > 0 and after[1] == 0:
        # It was being graded and now nothing of it can be. Whatever the cause
        # (the scenario became ungradeable, every call went void), the batch
        # shows less than the baseline did. That is a regression to look at,
        # not a blank row.
        return "regressed (no graded calls now)"
    if before[1] == 0 or after[1] == 0:
        return "no graded calls"
    old, new = before[0] / before[1], after[0] / after[1]
    if new == old:
        return "same"
    old_low, old_high = wilson_interval(*before)
    new_low, new_high = wilson_interval(*after)
    if new < old:
        return "regressed" if new_high < old_low else "regressed (within noise)"
    return "improved" if new_low > old_high else "improved (within noise)"


def _pairs(kind: str, before: dict[str, list[int]], after: dict[str, list[int]]) -> list[Change]:
    changes = []
    for name in sorted(set(before) | set(after)):
        was = (before[name][0], before[name][1]) if name in before else None
        now = (after[name][0], after[name][1]) if name in after else None
        changes.append(Change(kind, name, was, now, _judge(was, now)))
    return changes


def compare(baseline: Baseline, summary: Summary) -> list[Change]:
    chains = {name: [tally[0], tally[1]] for name, tally in summary.chains.items()}
    return _pairs("scenario", baseline.scenarios, summary.by_scenario) + _pairs(
        "chain", baseline.chains, chains
    )


def _group_names(groups: list[dict[str, Any]]) -> set[str]:
    return {str(g.get("label") or "") for g in groups}


def version_lines(baseline: Baseline, now: dict[Any, VersionTally]) -> list[str]:
    """The agent versions behind each side of a comparison, and what that does to it."""
    here = [now[k].to_json() for k in sorted(now)]
    out = ["agent version of the calls compared"]
    out.append(
        "  baseline: "
        + (
            "; ".join(str(g["label"]) for g in baseline.agent_versions)
            if baseline.agent_versions
            else "not recorded (made before versions were read from the trace)"
        )
    )
    out.append("  now:      " + ("; ".join(str(g["label"]) for g in here) or "no calls"))
    out.append("cost (as each call's own trace states it; units are never added together)")
    if not baseline.agent_versions or not any("cost" in g for g in baseline.agent_versions):
        out.append("  baseline cost: not recorded (baseline made before cost was kept)")
    else:
        for g in baseline.agent_versions:
            out.append(
                f"  baseline {g['label']}: {(g.get('cost') or {}).get('text', 'not recorded')}"
            )
    for g in here:
        out.append(f"  now {g['label']}: {g['cost']['text']}")
    if len(baseline.agent_versions) > 1 or len(here) > 1:
        out.append(
            "  WARNING: a side of this comparison reached more than one agent version "
            "(unknown counts as one): its rate pools calls that are not one test."
        )
    known_then = {g["label"] for g in baseline.agent_versions if g.get("agent_version")}
    known_now = {g["label"] for g in here if g.get("agent_version")}
    if known_then and known_now and known_then == known_now:
        out.append("  Both sides reached the same agent version: a change here is not the agent's.")
    elif known_then and known_now:
        out.append("  The two sides reached different agent versions.")
    else:
        out.append(
            "  At least one side has no observed version: this does not show which agent changed."
        )
    return out


def _rate(counts: tuple[int, int] | None) -> str:
    if counts is None:
        return "-"
    passed, total = counts
    if total == 0:
        return "0 graded"
    low, high = wilson_interval(passed, total)
    return f"{passed}/{total} {passed / total:.0%} ({low:.0%}-{high:.0%})"


def _total(changes: list[Change], side: str) -> tuple[int, int]:
    both = [c for c in changes if c.kind == "scenario" and c.before and c.after]
    counts = [getattr(c, side) for c in both]
    return (sum(c[0] for c in counts), sum(c[1] for c in counts))


def render_comparison(
    baseline: Baseline, changes: list[Change], summary: Summary | None = None
) -> str:
    lines = [f"baseline: {baseline.created}  {baseline.source}".rstrip()]
    if summary is not None:
        before = "not recorded" if baseline.not_reached is None else str(baseline.not_reached)
        lines.append(
            f"not reached (in no count below): before {before}, now {summary.not_reached} "
            f"of {summary.runs} attempted; {summary.reached} reached, {summary.graded} graded, "
            f"{summary.passed} passed"
        )
    was, now = _total(changes, "before"), _total(changes, "after")
    lines.append(
        f"scenarios in both: before {_rate(was)}, now {_rate(now)}  "
        f"[{_judge(was, now)}]  (95% intervals)"
    )
    regressions = [c for c in changes if c.regressed]
    lines.append(f"\nregressions: {len(regressions)}")
    for change in regressions:
        lines.append(f"  {change.kind:<9} {change.name}")
        lines.append(
            f"    before {_rate(change.before)}   now {_rate(change.after)}   "
            + (
                "BEYOND NOISE"
                if change.beyond_noise
                else "NOTHING GRADED NOW: find out why before trusting the rest"
                if change.after is not None and change.after[1] == 0
                else "within noise: repeat to be sure"
            )
        )
    lines.append("\nall")
    lines.append(f"  {'before':<24} {'now':<24} {'verdict':<26} name")
    for change in changes:
        label = change.name if change.kind == "scenario" else f"[chain] {change.name}"
        lines.append(
            f"  {_rate(change.before):<24} {_rate(change.after):<24} {change.verdict:<26} {label}"
        )
    return "\n".join(lines)


def comparison_failures(
    changes: list[Change],
    fail_on: str,
    completeness: Completeness | None = None,
    batch_versions: dict[Any, VersionTally] | None = None,
    baseline_versions: list[dict[str, Any]] | None = None,
    allow_mixed_versions: bool = False,
) -> list[str]:
    """Why a comparison should fail a pipeline, one line each; empty when it should not.

    ``never`` never fails. ``beyond-noise`` fails on a drop beyond noise. ``any`` fails on any
    drop, and on a baseline scenario that is gone from the batch. Both fail on a scenario with
    fewer graded calls than the baseline was made from, when the directory is not what was
    planned (a call that never ran, a file removed or edited), and when nothing of the baseline
    was found at all: an empty or wrong directory has no regression in it because it has
    nothing in it.
    """
    if fail_on == "never":
        return []
    batch_versions = batch_versions or {}
    baseline_versions = baseline_versions or []
    reasons: list[str] = []
    if not allow_mixed_versions:
        if len(batch_versions) > 1:
            reasons.append(
                f"the batch reached {len(batch_versions)} agent version groups, so it is not "
                "one test to compare"
            )
        if len(baseline_versions) > 1:
            reasons.append(
                f"the baseline was made from {len(baseline_versions)} agent version groups, so "
                "it is not one test to compare against"
            )
        known_now = any(v.known for v in batch_versions.values())
        known_then = any(g.get("agent_version") for g in baseline_versions)
        if known_now and not known_then:
            reasons.append(
                "this batch reached a known agent version but the baseline has none observed "
                "(made before versions were read, or from calls with no provider trace), so "
                "the two cannot be tied to one agent"
            )
    if completeness is not None and completeness.bad:
        reasons.append(f"the batch is {completeness.status.upper()}, so it is not comparable")
    scenarios = [c for c in changes if c.kind == "scenario" and c.before is not None]
    if scenarios and all(c.after is None for c in scenarios):
        reasons.append(
            f"none of the baseline's {len(scenarios)} scenario(s) is in this batch: nothing "
            "was compared"
        )
    # Fewer graded calls than the baseline was made from is less evidence, not "same": a batch
    # that lost a call (or a whole manifest) must not read as an unchanged one.
    reasons += [
        f"{c.kind} {c.name}: {c.after[1]} graded call(s) now, {c.before[1]} in the baseline"
        for c in changes
        if c.before is not None and c.after is not None and 0 < c.after[1] < c.before[1]
    ]
    if fail_on == "any":
        reasons += [f"{c.kind} {c.name}: {c.verdict}" for c in changes if c.regressed]
        reasons += [
            f"{c.kind} {c.name}: missing from this batch"
            for c in changes
            if c.verdict == "missing" and not reasons_cover(reasons, c)
        ]
    else:
        reasons += [f"{c.kind} {c.name}: {c.verdict}" for c in changes if c.beyond_noise]
    return reasons


def reasons_cover(reasons: list[str], change: Change) -> bool:
    """Whether ``reasons`` already names this change (no double line for one scenario)."""
    return any(r.startswith(f"{change.kind} {change.name}:") for r in reasons)
