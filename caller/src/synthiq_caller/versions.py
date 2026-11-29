"""Results split by the agent version each call actually reached.

A call's version is what the provider's own record of it states
(``traces/meta.py``), stored on the run as ``record.provider_meta``. Calls are
grouped by (provider, agent id, version, branch). A call with no observed
version is its own group, shown with the reason; it is never filled in from
the batch's label (``--target-version``), from a neighbouring call, or from a
later look at the agent.

Two readings use the groups:

- ``report``, ``scorecard`` and ``compare`` show every group, and flag a batch
  that spans more than one.
- ``gate`` and ``acceptance`` do not pool graded calls across groups. They
  refuse (exit 2) and name the groups, unless told ``--allow-mixed-versions``,
  and then judge each group on its own.

Runs stored before this was recorded have no block; they read as one unknown
group ("not recorded for this run"), so an old directory is not refused, and
is not shown as if it had a version.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from synthiq_caller.costs import OLD_COST, CostTally
from synthiq_caller.grading import NOT_REACHED, UNSCRIPTED
from synthiq_caller.traces.meta import group_key, is_known, label, no_cost, unknown

Key = tuple[str, str, str, str]

OLD_RUN = "not recorded for this run (it was stored before versions were read from the trace)"


MAX_REASONS = 8
OTHER_REASONS = "other reasons (more than the label lists)"


class MixedVersions(ValueError):
    """Graded calls that reached more than one agent version (or an unknown one beside one)."""


@dataclass
class VersionTally:
    meta: dict[str, Any]
    runs: int = 0
    passed: int = 0
    failed: int = 0
    # Placed and neither passed nor failed (void, ungraded, ungradeable, unscripted).
    other: int = 0
    # Calls the scenario could not follow (``grading.UNSCRIPTED``). Not in ``graded`` (#91
    # counts them as unjudged), but a verdict-bearing call all the same: the gate's unjudged
    # share is made of them, so they count toward which versions a batch spans.
    unscripted: int = 0
    # Calls that never connected or in which the agent never spoke. In no graded count, and
    # never what makes a batch "mixed": like an ungraded call they carry no result.
    not_reached: int = 0
    # Every distinct reason a call in an unknown group gives, with how many calls gave it.
    # The group is one (unknown is one version-less group however it came about), but its
    # label says which causes are in it.
    reasons: dict[str, int] = field(default_factory=dict)
    # What the calls in this group cost, as their own traces state it (``costs.py``).
    cost: CostTally = field(default_factory=CostTally)

    @property
    def graded(self) -> int:
        return self.passed + self.failed

    @property
    def counted(self) -> int:
        """Calls that bear on the verdict: graded, and unscripted. Not-reached never do."""
        return self.graded + self.unscripted

    @property
    def reached(self) -> int:
        return self.runs - self.not_reached

    @property
    def known(self) -> bool:
        return is_known(self.meta)

    def label(self) -> str:
        if self.known or len(self.reasons) < 2:
            return label(self.meta, next(iter(self.reasons), None))
        causes = "; ".join(f"{r} [{n} call(s)]" for r, n in self.reasons.items())
        return label(self.meta, causes)

    def add(self, outcome: str, meta: dict[str, Any]) -> None:
        self.runs += 1
        if outcome == "passed":
            self.passed += 1
        elif outcome == "failed":
            self.failed += 1
        elif outcome == NOT_REACHED:
            self.not_reached += 1
        elif outcome == UNSCRIPTED:
            self.unscripted += 1
        else:
            self.other += 1
        self.cost.add(meta)
        reason = meta.get("version_unknown_reason")
        if reason:
            self.note_reason(str(reason), 1)

    def note_reason(self, reason: str, count: int) -> None:
        # Bounded: a reason that carries a provider's error text must not grow the label
        # without limit, so past the cap the rest are counted together.
        if reason not in self.reasons and len(self.reasons) >= MAX_REASONS:
            reason = OTHER_REASONS
        self.reasons[reason] = self.reasons.get(reason, 0) + count

    def to_json(self) -> dict[str, Any]:
        return {
            **{
                k: self.meta.get(k)
                for k in (
                    "provider",
                    "agent_id",
                    "agent_version",
                    "branch_id",
                    "version_source",
                )
            },
            "version_unknown_reason": None
            if self.known
            else (next(iter(self.reasons), None) or OLD_RUN),
            "unknown_reasons": []
            if self.known
            else [{"reason": r, "calls": n} for r, n in self.reasons.items()],
            "label": self.label(),
            "calls": self.runs,
            "reached": self.reached,
            "not_reached": self.not_reached,
            "unscripted": self.unscripted,
            "passed": self.passed,
            "failed": self.failed,
            "graded": self.graded,
            "not_graded": self.other,
            "cost": self.cost.to_json(),
        }


def meta_of(payload: dict[str, Any]) -> dict[str, Any]:
    """The run's block, or unknown for a run stored without one."""
    record = payload.get("record")
    found = record.get("provider_meta") if isinstance(record, dict) else None
    return found if isinstance(found, dict) else {**unknown(OLD_RUN), **no_cost(OLD_COST)}


def key_of(payload: dict[str, Any]) -> Key:
    return group_key(meta_of(payload))


def add_to(versions: dict[Key, VersionTally], payload: dict[str, Any]) -> None:
    meta = meta_of(payload)
    tally = versions.setdefault(group_key(meta), VersionTally(meta=meta))
    tally.add(str(payload.get("grade", {}).get("outcome", "")), meta)


def merge(into: dict[Key, VersionTally], other: dict[Key, VersionTally]) -> None:
    for key, one in other.items():
        total = into.setdefault(key, VersionTally(meta=one.meta))
        total.runs += one.runs
        total.passed += one.passed
        total.failed += one.failed
        total.other += one.other
        total.not_reached += one.not_reached
        total.unscripted += one.unscripted
        total.cost.merge(one.cost)
        for reason, count in one.reasons.items():
            total.note_reason(reason, count)


def graded_groups(versions: dict[Key, VersionTally]) -> list[VersionTally]:
    """The groups with a verdict-bearing call in them (graded or unscripted), in a fixed order."""
    return [versions[k] for k in sorted(versions) if versions[k].counted]


def spans(versions: dict[Key, VersionTally]) -> bool:
    """More than one group among the calls that were graded."""
    return len(graded_groups(versions)) > 1


def mixed_error(versions: dict[Key, VersionTally], *, what: str = "gate") -> str:
    groups = graded_groups(versions)
    listed = "; ".join(
        f"{g.label()} ({g.graded} graded, {g.unscripted} unscripted)" for g in groups
    )
    return (
        f"the graded calls reached {len(groups)} different agent versions, so one pass rate "
        f"over them is not a claim about any one version: {listed}. Judge each version on its "
        f"own, or pass --allow-mixed-versions to have the {what} judge each version separately"
    )


def refuse_mixed(versions: dict[Key, VersionTally], *, allow: bool, what: str = "gate") -> bool:
    """Raise ``MixedVersions`` when graded calls span groups and ``allow`` is not set.

    Returns whether the batch is mixed (and so was allowed to go on).
    """
    if not spans(versions):
        return False
    if not allow:
        raise MixedVersions(mixed_error(versions, what=what))
    return True


def lines(versions: dict[Key, VersionTally], labels: list[str] | None = None) -> list[str]:
    """The per-version section of a report, and what the operator's label says against it."""
    if not versions:
        return []
    out = ["", "agent version (as each call's own provider record states it)"]
    for key in sorted(versions):
        one = versions[key]
        out.append(
            f"  {one.label()}: {one.runs} call(s), {one.reached} reached, "
            f"{one.passed} passed of {one.graded} graded"
            + (f", {one.not_reached} not reached" if one.not_reached else "")
            + (f", {one.unscripted} unscripted" if one.unscripted else "")
            + (f", {one.other} not graded" if one.other else "")
        )
        out.append(f"    cost: {one.cost.text()}")
    if len(versions) > 1:
        whole = CostTally()
        for one in versions.values():
            whole.merge(one.cost)
        out.append(f"  cost, all groups (each unit on its own): {whole.text()}")
        out.append(
            f"  WARNING: these calls reached {len(versions)} different agent version groups "
            "(unknown counts as its own). Their results are not one test; do not read the "
            "totals above as one version's."
        )
    out += label_lines(labels or [], versions)
    return out


def _stated(entry: dict[str, Any]) -> str:
    target = entry.get("target") or {}
    return str(target.get("version_label") or target.get("version") or "")


def operator_labels(root: str | Path) -> list[str]:
    """The ``--target-version`` labels the batches in a directory were run with."""
    from synthiq_caller import manifest

    found = manifest.load(root)
    if not found:
        return []
    return sorted({s for e in found["entries"] if e.get("kind") == "batch" and (s := _stated(e))})


def label_lines(labels: list[str], versions: dict[Key, VersionTally]) -> list[str]:
    """What the operator typed, set against what the calls showed. Never the other way round."""
    if not labels:
        return []
    shown = sorted({v.meta["agent_version"] for v in versions.values() if v.known})
    text = ", ".join(repr(x) for x in labels)
    out = [f"  operator's label (--target-version, typed by whoever ran the batch): {text}"]
    if not shown:
        out.append("  No call states a version, so nothing here confirms or contradicts the label.")
    elif set(labels) != set(shown) or len(labels) != len(shown):
        out.append(
            "  The label DISAGREES with the observed version(s) "
            + ", ".join(repr(x) for x in shown)
            + ". The observed version is the one that counts."
        )
    return out


NOT_OBSERVED = "agent version not observed for any call: results cannot be tied to a version"


def none_observed(versions: dict[Key, VersionTally]) -> bool:
    """Graded calls exist and not one of their groups has a known version."""
    groups = graded_groups(versions)
    return bool(groups) and not any(g.known for g in groups)
