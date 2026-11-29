"""One page that says how a set of test calls went, and how that compares with last time.

    synthiq-caller scorecard runs/monday runs/tuesday --out card.html \\
        --previous last-week.html --faults faults.json

The numbers are ``report.summarise`` over each directory, added together; the
comparison is ``compare.compare`` against a baseline. This module adds what a
page needs beyond the text report: failures grouped by fault class and last
step, and each said/heard/stored disagreement with where "stored" came from.

The page is a single file with no outside assets, readable in light and dark.
Its numbers, and a baseline of them, are embedded in it (and written beside it
as ``.json``), so the next scorecard can be compared with it by passing the page
itself as ``--previous``. A file made by ``synthiq-caller baseline`` works too.

**Fault classes.** A failed call says where it stopped, not whose fault it was.
That is a person's judgement, so it comes from a ``--faults`` file mapping
``"<directory name>/<run file>"`` to one of ``FAULT_CLASSES``; a failure nobody
has classified is shown as ``unclassified``, never guessed. The one automatic
class is ``rig``, for a call whose trace could not be read.
"""

from __future__ import annotations

import html
import json
import math
import re
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from synthiq_caller.compare import Baseline, compare, make_baseline
from synthiq_caller.completeness import check as check_completeness
from synthiq_caller.completeness import combine, read_json, read_run
from synthiq_caller.grading import NOT_REACHED, UNSCRIPTED
from synthiq_caller.jsonio import write_json
from synthiq_caller.mutation_watch import describe as describe_writes
from synthiq_caller.report import FieldTally, Summary, failing_step, summarise
from synthiq_caller.stats import describe, wilson_interval
from synthiq_caller.timing import TimingTally, describe_timing
from synthiq_caller.traces.common import UNAVAILABLE, UNAVAILABLE_KEY
from synthiq_caller.versions import label_lines, operator_labels, spans
from synthiq_caller.versions import merge as merge_versions

# "unknown": the call was not answered, died or ran out of time; nobody can say whose doing.
FAULT_CLASSES = ("agent", "scenario", "fixture", "rig", "unknown", "unclassified")
NO_STEP = "(no step recorded)"
_DATA = re.compile(r'<script type="application/json" id="scorecard-data">(.*?)</script>', re.DOTALL)


def merged(summaries: list[Summary]) -> Summary:
    """Several directories' summaries as one."""
    total = Summary()
    for one in summaries:
        total.runs += one.runs
        total.passed += one.passed
        total.failed += one.failed
        total.ungraded += one.ungraded
        total.not_reached += one.not_reached
        total.unscripted += one.unscripted
        total.not_reached_calls += one.not_reached_calls
        total.unscripted_calls += one.unscripted_calls
        for why, count in one.not_reached_causes.items():
            total.not_reached_causes[why] = total.not_reached_causes.get(why, 0) + count
        for name, count in one.not_reached_by_scenario.items():
            total.not_reached_by_scenario[name] = total.not_reached_by_scenario.get(name, 0) + count
        total.void += one.void
        total.rig_failed += one.rig_failed
        total.ungradeable += one.ungradeable
        total.synthetic_calls += one.synthetic_calls
        total.consent_missing_calls += one.consent_missing_calls
        total.excluded += one.excluded
        for who, count in one.faults.items():
            total.faults[who] = total.faults.get(who, 0) + count
        total.rehearsals += one.rehearsals
        total.timing.merge(one.timing)
        for key, count in one.writes.items():
            total.writes[key] = total.writes.get(key, 0) + count
        for name, (passed, graded) in one.by_scenario.items():
            tally = total.by_scenario.setdefault(name, [0, 0])
            tally[0] += passed
            tally[1] += graded
        for name, (passed, placed) in one.by_scenario_placed.items():
            tally = total.by_scenario_placed.setdefault(name, [0, 0])
            tally[0] += passed
            tally[1] += placed
        for name, field_tally in one.fields.items():
            into = total.fields.setdefault(name, FieldTally())
            for key, value in asdict(field_tally).items():
                setattr(into, key, getattr(into, key) + value)
        for name, counts in one.chains.items():
            chain = total.chains.setdefault(name, [0, 0, 0])
            for index, value in enumerate(counts):
                chain[index] += value
        merge_versions(total.versions, one.versions)
        total.failures += one.failures
        total.chain_failures += one.chain_failures
        total.blocked += one.blocked
    return total


def _last_step(payload: dict[str, Any]) -> str:
    path = (payload.get("trace") or {}).get("step_path") or []
    return str(path[-1]) if path else NO_STEP


def _fault(key: str, payload: dict[str, Any], faults: dict[str, str]) -> str:
    # A person's ruling first, then what the grader charged the call to.
    chosen = faults.get(key) or payload.get("fault") or payload["grade"].get("fault") or ""
    if chosen:
        return str(chosen)
    if payload["grade"]["outcome"] == NOT_REACHED:
        return ""  # nobody is charged: nothing of the agent's was there to judge
    if payload["grade"]["outcome"] == UNSCRIPTED:
        return "scenario"
    if payload["grade"]["outcome"] not in ("passed", "failed"):
        if payload.get("trace_error") or not payload.get("trace"):
            return "rig"
        return "scenario"  # a trace, and nothing in the scenario that could be checked
    return "unclassified"


def _has_unavailable(payload: dict[str, Any]) -> bool:
    """A call in which the platform held back some tool's result (see ``traces.common``)."""
    calls = (payload.get("trace") or {}).get("tool_calls") or []
    return any(
        c.get("result") == UNAVAILABLE or UNAVAILABLE_KEY in (c.get("arguments") or {})
        for c in calls
    )


def _why_ungraded(payload: dict[str, Any]) -> str:
    if payload["grade"].get("reason"):
        return f"{payload['grade']['outcome']}: {payload['grade']['reason']}"
    if payload.get("trace_error"):
        return str(payload["trace_error"])
    if not payload.get("trace"):
        return "no trace"
    unchecked = [c["what"] for c in payload["grade"]["checks"] if "NOT CHECKED" in c["what"]]
    return "; ".join(unchecked) if unchecked else "no expectations"


def build(
    directories: list[Path] | list[str],
    *,
    faults: dict[str, str] | None = None,
    previous: Baseline | None = None,
    title: str = "",
) -> dict[str, Any]:
    faults = dict(faults or {})
    for key, value in faults.items():
        if value not in FAULT_CLASSES:
            raise ValueError(f"fault class for {key} must be one of {FAULT_CLASSES}, not {value!r}")
    roots = [Path(d) for d in directories]
    summary = merged([summarise(root) for root in roots])

    groups: dict[tuple[str, str], dict[str, Any]] = {}
    not_graded: list[dict[str, Any]] = []
    disagreements: dict[str, list[dict[str, Any]]] = {}
    # scenario -> outcome class -> calls. One count per class, not one lump.
    scenario_classes: dict[str, dict[str, int]] = {}
    unavailable_calls = unverified_calls = 0
    class_reasons: dict[str, dict[str, int]] = {}
    for root in roots:
        for path in sorted(root.glob("run-*.json")):
            payload = read_run(path)
            grade = payload["grade"]
            name, key = grade["scenario"], f"{root.name}/{path.name}"
            if _has_unavailable(payload):
                unavailable_calls += 1
            if payload.get("labels_unverified"):
                unverified_calls += 1
            if grade["outcome"] not in ("passed", "failed"):
                # void, ungradeable, ungraded, unscripted and not reached: placed, and in
                # neither the passed nor the graded count.
                kinds = scenario_classes.setdefault(name, {})
                kinds[grade["outcome"]] = kinds.get(grade["outcome"], 0) + 1
                why = _why_ungraded(payload)
                by_reason = class_reasons.setdefault(grade["outcome"], {})
                by_reason[why] = by_reason.get(why, 0) + 1
                not_graded.append(
                    {
                        "run": key,
                        "scenario": name,
                        "outcome": grade["outcome"],
                        "fault": _fault(key, payload, faults),
                        "reason": why,
                    }
                )
            elif grade["outcome"] == "failed":
                fault, step = _fault(key, payload, faults), _last_step(payload)
                group = groups.setdefault(
                    (fault, step),
                    {
                        "fault": fault,
                        "last_step": step,
                        "count": 0,
                        "scenarios": [],
                        "runs": [],
                        "checks": [],
                        "stopped_at": failing_step(payload),
                    },
                )
                group["count"] += 1
                group["runs"].append(key)
                if name not in group["scenarios"]:
                    group["scenarios"].append(name)
                for check in grade["checks"]:
                    if not check["passed"] and check["what"] not in group["checks"]:
                        group["checks"].append(check["what"])
            for row in grade["fields"]:
                wrong = row["stored"] is not None and not row["stored_matches"]
                if row["heard_matches"] is False or wrong:
                    disagreements.setdefault(row["field"], []).append(
                        {
                            "run": key,
                            "scenario": name,
                            "said": row["said"],
                            "heard": row["heard"],
                            "stored": row["stored"],
                            "stored_source": row.get("stored_source", ""),
                        }
                    )

    graded = summary.passed + summary.failed
    not_run: dict[tuple[str, str], int] = {}
    for item in summary.blocked:
        pair = (str(item.get("scenario_file", "")), str(item.get("reason", "")))
        not_run[pair] = not_run.get(pair, 0) + 1
    class_reasons["not_run"] = {}
    for (_, reason), count in not_run.items():
        class_reasons["not_run"][reason] = class_reasons["not_run"].get(reason, 0) + count
    shape = combine([check_completeness(root) for root in roots])
    labels = sorted({x for root in roots for x in operator_labels(root)})
    baseline = make_baseline(
        summary, source=", ".join(root.name for root in roots), completeness=shape.status
    )
    card: dict[str, Any] = {
        "title": title or "Scorecard",
        "completeness": shape.to_json(),
        "generated": datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
        "sources": [root.name for root in roots],
        "calls": summary.runs,
        "passed": summary.passed,
        "failed": summary.failed,
        # "ungraded" keeps its old meaning (no verdict: ungraded + void + ungradeable); the split
        # is in the new keys "ungraded_only" and "classes", which a reader of the old key ignores.
        "ungraded": summary.ungraded + summary.void + summary.ungradeable,
        "ungraded_only": summary.ungraded,
        "void": summary.void,
        "ungradeable": summary.ungradeable,
        "unscripted": summary.unscripted,
        # The three counts: reached, graded and passed. Not-reached calls are in "attempted"
        # and in neither of the others.
        "not_reached": summary.not_reached,
        "reached": summary.reached,
        "attempted": summary.runs,
        "classes": {
            "passed": summary.passed,
            "failed": summary.failed,
            "void": summary.void,
            "ungradeable": summary.ungradeable,
            "ungraded": summary.ungraded,
            "unscripted": summary.unscripted,
            "not_reached": summary.not_reached,
            "not_run": sum(not_run.values()),
        },
        "not_reached_causes": dict(sorted(summary.not_reached_causes.items())),
        "unscripted_words": summary.unscripted_words(),
        "class_reasons": {
            name: [{"reason": r, "count": c} for r, c in sorted(found.items())]
            for name, found in class_reasons.items()
        },
        "rehearsals": summary.rehearsals,
        # Results by the agent version each call reached; unknown is its own group.
        "versions": [summary.versions[k].to_json() for k in sorted(summary.versions)],
        "versions_mixed": len(summary.versions) > 1,
        "versions_mixed_graded": spans(summary.versions),
        # The operator's own label for the batch, kept apart from what the calls showed.
        "operator_version_labels": labels,
        "operator_label_notes": [x.strip() for x in label_lines(labels, summary.versions)],
        "unavailable_calls": unavailable_calls,
        "labels_unverified_calls": unverified_calls,
        "failed_by_fault": dict(sorted(summary.faults.items())),
        "timing": summary.timing.to_json(),
        "undeclared_writes": dict(summary.writes),
        "synthetic_calls": summary.synthetic_calls,
        "consent_missing_calls": summary.consent_missing_calls,
        "graded": graded,
        "rate": summary.passed / graded if graded else 0.0,
        "interval": list(wilson_interval(summary.passed, graded)),
        "scenarios": [
            {
                "scenario": name,
                "passed": passed,
                "graded": total,
                "ungraded": sum(
                    scenario_classes.get(name, {}).get(k, 0)
                    for k in ("ungraded", "void", "ungradeable")
                ),
                "ungraded_only": scenario_classes.get(name, {}).get("ungraded", 0),
                "void": scenario_classes.get(name, {}).get("void", 0),
                "ungradeable": scenario_classes.get(name, {}).get("ungradeable", 0),
                "unscripted": scenario_classes.get(name, {}).get(UNSCRIPTED, 0),
                "not_reached": scenario_classes.get(name, {}).get(NOT_REACHED, 0),
                "interval": list(wilson_interval(passed, total)),
            }
            for name, (passed, total) in sorted(summary.by_scenario.items())
        ],
        "chains": [
            {"chain": name, "passed": c[0], "graded": c[1], "proved_nothing": c[2]}
            for name, c in sorted(summary.chains.items())
        ],
        "chain_failures": list(summary.chain_failures),
        "failure_groups": sorted(
            groups.values(), key=lambda g: (-g["count"], g["fault"], g["last_step"])
        ),
        "not_graded": not_graded,
        "fields": [
            {"field": name, **asdict(tally), "disagreements": disagreements.get(name, [])}
            for name, tally in sorted(summary.fields.items())
        ],
        "not_run": [
            {"scenario_file": file, "reason": reason, "count": count}
            for (file, reason), count in sorted(not_run.items())
        ],
        "baseline": baseline.to_json(),
        "comparison": None,
    }
    if previous is not None:
        changes = compare(previous, summary)
        both = [c for c in changes if c.kind == "scenario" and c.before and c.after]
        card["comparison"] = {
            "previous_created": previous.created,
            "previous_source": previous.source,
            # Only scenarios run both times: a like-for-like total.
            "before": [sum(c.before[0] for c in both if c.before), _graded(both, "before")],
            "now": [sum(c.after[0] for c in both if c.after), _graded(both, "after")],
            "regressions": sum(c.regressed for c in changes),
            "beyond_noise": sum(c.beyond_noise for c in changes),
            "changes": [
                {
                    "kind": c.kind,
                    "name": c.name,
                    "before": list(c.before) if c.before else None,
                    "now": list(c.after) if c.after else None,
                    "verdict": c.verdict,
                }
                for c in changes
            ],
        }
    return card


def _graded(changes: list[Any], side: str) -> int:
    return sum(getattr(c, side)[1] for c in changes)


def load_previous(path: str | Path) -> Baseline:
    """An earlier result to compare with: a scorecard page, its ``.json``, or a baseline file."""
    text = Path(path).read_text(encoding="utf-8")
    if Path(path).suffix.lower() == ".json":
        data = read_json(Path(path))
    else:
        found = _DATA.search(text)
        if not found:
            raise ValueError(f"{path} is not a scorecard page: it carries no scorecard data")
        data = json.loads(found.group(1))
    if isinstance(data, dict) and isinstance(data.get("baseline"), dict):
        data = data["baseline"]  # a scorecard; a bare baseline file has no such key
    if not isinstance(data, dict) or "scenarios" not in data:
        raise ValueError(f"{path} holds neither a scorecard nor a baseline")
    return Baseline(
        created=str(data.get("created", "")),
        source=str(data.get("source", "")),
        scenarios={str(k): [int(v[0]), int(v[1])] for k, v in data["scenarios"].items()},
        chains={str(k): [int(v[0]), int(v[1])] for k, v in (data.get("chains") or {}).items()},
        not_reached=data["not_reached"] if isinstance(data.get("not_reached"), int) else None,
    )


def load_faults(path: str | Path) -> dict[str, str]:
    data = read_json(Path(path))
    if not isinstance(data, dict):
        raise ValueError("a faults file is one object: run -> fault class")
    return {str(k): str(v) for k, v in data.items()}


# --- the page -------------------------------------------------------------------------

_STYLE = """
:root { --bg:#fbfaf8; --fg:#1c2430; --muted:#5b6675; --line:#d9dee5; --card:#ffffff;
  --head:#0d54a0; --ok:#1c7c4a; --bad:#a3301f; --warn:#8a5a00; --bar:#e6eaf0; }
@media (prefers-color-scheme: dark) { :root { --bg:#12161c; --fg:#e7ebf0; --muted:#9aa6b4;
  --line:#2b3442; --card:#19202a; --head:#7fb4ee; --ok:#5ed39a; --bad:#f09a86; --warn:#e6b450;
  --bar:#263040; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--fg);
  font:15px/1.5 system-ui, "Segoe UI", sans-serif; }
main { max-width:1040px; margin:0 auto; padding:24px 16px 56px; }
h1 { font-size:26px; margin:0 0 4px; }
h2 { font-size:18px; margin:32px 0 8px; color:var(--head); }
.meta { color:var(--muted); margin:0 0 16px; }
.headline { font-size:20px; margin:0 0 4px; }
.headline strong { font-size:34px; }
.wrap { overflow-x:auto; background:var(--card); border:1px solid var(--line);
  border-radius:8px; }
table { border-collapse:collapse; width:100%; min-width:640px; }
th, td { text-align:left; vertical-align:top; padding:8px 10px;
  border-bottom:1px solid var(--line); }
th { font-weight:600; color:var(--muted); font-size:13px; }
tr:last-child td { border-bottom:0; }
td.n, th.n { text-align:right; font-variant-numeric:tabular-nums; }
.ok { color:var(--ok); font-weight:600; } .bad { color:var(--bad); font-weight:600; }
.warn { color:var(--warn); font-weight:600; } .muted { color:var(--muted); }
.range { position:relative; height:10px; min-width:140px; background:var(--bar);
  border-radius:5px; }
.range i { position:absolute; top:0; bottom:0; background:var(--head); opacity:.45;
  border-radius:5px; }
.range b { position:absolute; top:-3px; bottom:-3px; width:3px; background:var(--fg);
  border-radius:2px; }
code { font:13px ui-monospace, Consolas, monospace; }
"""

_VERDICT_CLASS = {
    "regressed": "bad",
    "regressed (within noise)": "warn",
    "improved": "ok",
    "improved (within noise)": "ok",
    "missing": "warn",
}
_FAULT_CLASS = {"agent": "bad", "unclassified": "warn"}


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _span(css: str, text: Any) -> str:
    return f'<span class="{css}">{_e(text)}</span>'


def _range(passed: int, graded: int, interval: list[float]) -> str:
    if not graded:
        return _span("muted", "not graded")
    low, high = (round(x * 100, 1) for x in interval)
    at = round(passed / graded * 100, 1)
    label = f"{passed} of {graded}; 95% interval {low:.0f}% to {high:.0f}%"
    return (
        f'<div class="range" role="img" aria-label="{_e(label)}">'
        f'<i style="left:{low}%;width:{max(high - low, 1)}%"></i>'
        f'<b style="left:calc({at}% - 1px)"></b></div>'
    )


def percent(passed: int, total: int) -> str:
    """A percentage cut down to one decimal place, never rounded up."""
    return f"{passed * 1000 // total / 10:.1f}%" if total > 0 else "-"


def rate_text(passed: int, total: int, word: str) -> str:
    """Counts first, then the percentage: '2 of 3 graded (66.6%)'."""
    return f"{passed} of {total} {word} ({percent(passed, total)})"


_CLASS_ROWS = (
    ("passed", "Passed", "ok"),
    ("failed", "Failed", "bad"),
    ("void", "Void (rig could not answer)", "warn"),
    ("ungradeable", "Ungradeable", "warn"),
    ("ungraded", "Ungraded", "warn"),
    ("unscripted", "Unscripted question (fix the scenario)", "warn"),
    ("not_reached", "Not reached (never connected, or the agent never spoke)", "warn"),
    ("not_run", "Not run", "muted"),
)


def _classes(card: dict[str, Any]) -> list[str]:
    reasons = card.get("class_reasons", {})
    rows = []
    for key, label, css in _CLASS_ROWS:
        why = "<br>".join(f"{_e(r['reason'])} ({r['count']})" for r in reasons.get(key, []))
        rows.append([_span(css, label), str(card["classes"][key]), why or _span("muted", "-")])
    rows.append(
        [
            _span("warn" if card["unavailable_calls"] else "muted", "Unavailable"),
            str(card["unavailable_calls"]),
            _span("muted", "calls where the platform withheld a tool's result; not checked"),
        ]
    )
    return [
        "<h2>Every outcome</h2>",
        _table([("Outcome", False), ("Calls", True), ("Why", False)], rows),
    ]


def _marks(card: dict[str, Any]) -> list[str]:
    calls = card["calls"]
    out = []
    if card.get("rehearsals"):
        out.append(
            f'<p class="bad"><strong>REHEARSAL (scripted agent)</strong>: {card["rehearsals"]} '
            f"of {calls} calls were placed against a scripted stand-in, not an agent. They show "
            "the rig runs; they show nothing about any agent.</p>"
        )
    out.append(
        f'<p class="meta">Synthetic voice: {card["synthetic_calls"]} of {calls} calls played a '
        f"synthetic clip. Labels unverified: {card['labels_unverified_calls']} of {calls} calls "
        "used a clip whose label no person has confirmed.</p>"
    )
    if card.get("consent_missing_calls"):
        out.append(
            f'<p class="bad"><strong>Consent record missing</strong>: '
            f"{card['consent_missing_calls']} of {calls} calls played a clip with no lawful "
            "basis or consent record, allowed for the run.</p>"
        )
    return out


def _pair(value: list[int] | None) -> str:
    return f"{value[0]} of {value[1]}" if value else _span("muted", "-")


def _table(head: list[tuple[str, bool]], rows: list[list[str]]) -> str:
    def cell(tag: str, index: int, inner: str) -> str:
        return f"<{tag}{' class=n' if head[index][1] else ''}>{inner}</{tag}>"

    top = "".join(cell("th", i, _e(text)) for i, (text, _) in enumerate(head))
    body = "".join(
        "<tr>" + "".join(cell("td", i, inner) for i, inner in enumerate(row)) + "</tr>"
        for row in rows
    )
    return f'<div class="wrap"><table><tr>{top}</tr>{body}</table></div>'


def _comparison(card: dict[str, Any]) -> list[str]:
    change = card["comparison"]
    before, now = change["before"], change["now"]
    worse = change["regressions"]
    noise = (
        f"{change['beyond_noise']} beyond what chance explains"
        if change["beyond_noise"]
        else "none beyond what chance explains; repeat to be sure"
    )
    return [
        "<h2>Against the previous result</h2>",
        f"<p>Previous: {_e(change['previous_created'])} {_e(change['previous_source'])}. "
        f"Scenarios run both times: before {_e(describe(before[0], before[1]))}; "
        f"now {_e(describe(now[0], now[1]))}. "
        f"Got worse: {worse}" + (f" ({noise})." if worse else ".") + "</p>",
        _table(
            [("", False), ("Name", False), ("Before", True), ("Now", True), ("Verdict", False)],
            [
                [
                    _e(c["kind"]),
                    _e(c["name"]),
                    _pair(c["before"]),
                    _pair(c["now"]),
                    _span(_VERDICT_CLASS.get(c["verdict"], "muted"), c["verdict"]),
                ]
                for c in change["changes"]
            ],
        ),
    ]


def _fields(card: dict[str, Any]) -> list[str]:
    if not card["fields"]:
        return ['<p class="muted">No call carried a checked field.</p>']
    stored = sum(f["answered"] - f["not_stored"] for f in card["fields"])
    fetched = sum(f["read_back"] for f in card["fields"])
    parts = [
        _table(
            [
                ("Field", False),
                ("Answered", True),
                ("Stored correctly", True),
                ("Misheard", True),
                ("Stored wrongly", True),
                ("Not stored", True),
                ("Read back", True),
            ],
            [
                [_e(f["field"])]
                + [
                    str(f[k])
                    for k in (
                        "answered",
                        "stored_correctly",
                        "misheard",
                        "mis_stored",
                        "not_stored",
                        "read_back",
                    )
                ]
                for f in card["fields"]
            ],
        ),
        f'<p class="meta">"Stored" was read back from the system under test in {fetched} of '
        f"{stored} cases; the rest is what the agent's tool was sent.</p>",
    ]
    rows = [
        [
            _e(f["field"]),
            f"<code>{_e(d['run'])}</code>",
            _e(d["said"]),
            _e(d["heard"] if d["heard"] is not None else "-"),
            _e(d["stored"] if d["stored"] is not None else "-"),
            _e(d["stored_source"] or "-"),
        ]
        for f in card["fields"]
        for d in f["disagreements"]
    ]
    if rows:
        head = ["Field", "Run", "Said", "Heard", "Stored", "Stored taken from"]
        parts += ["<h2>Each disagreement</h2>", _table([(h, False) for h in head], rows)]
    return parts


def _versions(card: dict[str, Any]) -> list[str]:
    """The agent versions the calls reached, as each call's own provider record states."""
    versions = card.get("versions") or []
    if not versions:
        return []
    parts = ["<h2>Agent version</h2>"]
    if card.get("versions_mixed"):
        parts.append(
            '<p class="bad"><strong>WARNING:</strong> these calls reached more than one '
            "agent version group. The pooled rate above mixes them; read each row.</p>"
        )
    parts.append(
        _table(
            [
                ("Agent version", False),
                ("Calls", True),
                ("Reached", True),
                ("Not reached", True),
                ("Graded", True),
                ("Passed", True),
                ("Failed", True),
                ("Cost (per unit; never added across units)", False),
            ],
            [
                [
                    _e(v["label"]),
                    str(v["calls"]),
                    str(v["reached"]),
                    str(v["not_reached"]),
                    str(v["graded"]),
                    str(v["passed"]),
                    str(v["failed"]),
                    _e(v["cost"]["text"]),
                ]
                for v in versions
            ],
        )
    )
    notes = "".join(f"<li>{_e(n)}</li>" for n in card.get("operator_label_notes") or [])
    if notes:
        parts.append(f"<ul>{notes}</ul>")
    return parts


def render_html(card: dict[str, Any]) -> str:
    graded = card["graded"]
    rate = percent(card["passed"], graded) if graded else "none graded"
    low, high = card["interval"]
    interval = (
        f"; 95% interval {math.floor(low * 1000) / 10:.1f}% to {math.floor(high * 1000) / 10:.1f}%"
    )
    parts = [
        f"<h1>{_e(card['title'])}</h1>",
        f'<p class="meta">Generated {_e(card["generated"])} from '
        f"{_e(', '.join(card['sources']))}. Graded from each call's own tool results and "
        "stored values.</p>",
        f'<p class="headline"><strong>{_e(rate)}</strong> passed: '
        f"{_e(rate_text(card['passed'], graded, 'graded'))}{_e(interval if graded else '')}</p>",
        f'<p class="meta">Of every call attempted: '
        f"{_e(rate_text(card['passed'], card['attempted'], 'attempted'))}. Calls the rig spoiled "
        "or that could not be graded are in this one and not in the first.</p>",
        *_marks(card),
        f'<p class="meta">{card["calls"]} calls attempted: {card["reached"]} reached, '
        f"{card['graded']} graded, {card['passed']} passed. Not reached: {card['not_reached']}. "
        f"Failed {card['failed']}, void {card['void']}, ungradeable {card['ungradeable']}, "
        f"ungraded {card['ungraded_only']}, unscripted {card['unscripted']}. Not run: "
        f"{sum(n['count'] for n in card['not_run'])}.</p>",
    ]
    if card["not_reached"]:
        parts.append(
            f'<p class="warn">{card["not_reached"]} of {card["attempted"]} call(s) were not '
            "reached: they are not counted as passed and are not in the graded count.</p>"
        )
    parts += _versions(card)
    parts += _classes(card)
    if card.get("comparison"):
        parts += _comparison(card)

    parts.append("<h2>By scenario</h2>")
    parts.append(
        _table(
            [
                ("Scenario", False),
                ("Passed", True),
                ("Not reached", True),
                ("Other, not graded", True),
                ("95% interval", False),
            ],
            [
                [
                    _e(s["scenario"]),
                    _span(
                        "ok" if s["passed"] == s["graded"] else "bad",
                        f"{s['passed']} of {s['graded']}",
                    )
                    if s["graded"]
                    else _span("muted", "-"),
                    str(s["not_reached"]),
                    str(s["ungraded"] + s["unscripted"]),
                    _range(s["passed"], s["graded"], s["interval"]),
                ]
                for s in card["scenarios"]
            ],
        )
    )

    if card["chains"]:
        parts.append("<h2>Chains of calls, each graded as one</h2>")
        parts.append(
            _table(
                [("Chain", False), ("Passed", True), ("Proved nothing", True)],
                [
                    [_e(c["chain"]), f"{c['passed']} of {c['graded']}", str(c["proved_nothing"])]
                    for c in card["chains"]
                ],
            )
        )
        if card["chain_failures"]:
            items = "".join(f"<li>{_e(line)}</li>" for line in card["chain_failures"])
            parts.append(f"<ul>{items}</ul>")

    parts.append("<h2>Failures, by fault class and last step</h2>")
    if card["failure_groups"]:
        head = ["Fault", "Last step", "Calls", "Scenarios", "Failed checks", "Stopped at"]
        parts.append(
            _table(
                [(h, h == "Calls") for h in head],
                [
                    [
                        _span(_FAULT_CLASS.get(g["fault"], "muted"), g["fault"]),
                        f"<code>{_e(g['last_step'])}</code>",
                        str(g["count"]),
                        "<br>".join(_e(s) for s in g["scenarios"]),
                        "<br>".join(_e(c) for c in g["checks"]),
                        _e(g["stopped_at"]),
                    ]
                    for g in card["failure_groups"]
                ],
            )
        )
    else:
        parts.append('<p class="muted">No graded call failed.</p>')

    if card["unscripted_words"]:
        parts.append("<h2>Unscripted questions: fix the scenario</h2>")
        parts.append(
            '<p class="meta">The agent asked these and the scenario has no answer. Running '
            "the call again asks the same question.</p>"
        )
        for name, said in card["unscripted_words"].items():
            items = "".join(f"<li>{_e(words)}</li>" for words in said)
            parts.append(f"<p><code>{_e(name)}</code></p><ul>{items}</ul>")

    if card["not_graded"]:
        parts.append("<h2>Not graded</h2>")
        parts.append(
            _table(
                [("Run", False), ("Scenario", False), ("Fault", False), ("Why", False)],
                [
                    [
                        f"<code>{_e(n['run'])}</code>",
                        _e(n["scenario"]),
                        _e(n["fault"]),
                        _e(n["reason"]),
                    ]
                    for n in card["not_graded"]
                ],
            )
        )

    parts.append("<h2>Response time, re-asks, call length</h2>")
    # A card written before these were measured has no "timing": not measured.
    timing = card.get("timing") or TimingTally().to_json()
    parts += [f'<p class="meta">{_e(line)}</p>' for line in describe_timing(timing)]

    writes = describe_writes(card.get("undeclared_writes") or {})
    if writes:
        parts.append("<h2>Undeclared writes</h2>")
        parts += [f'<p class="meta">{_e(line.strip())}</p>' for line in writes]

    parts.append("<h2>Said, heard, stored</h2>")
    parts += _fields(card)

    if card["not_run"]:
        parts.append("<h2>Not run</h2>")
        parts.append(
            _table(
                [("Scenario file", False), ("Times", True), ("Reason", False)],
                [
                    [_e(n["scenario_file"]), str(n["count"]), _e(n["reason"])]
                    for n in card["not_run"]
                ],
            )
        )

    # "<" is escaped so nothing an agent said can close the data block.
    data = json.dumps(card, ensure_ascii=False).replace("<", "\\u003c")
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{_e(card['title'])}</title>\n<style>{_STYLE}</style>\n</head>\n<body>\n<main>\n"
        + "\n".join(parts)
        + "\n</main>\n"
        + f'<script type="application/json" id="scorecard-data">{data}</script>\n'
        + "</body>\n</html>\n"
    )


def write(card: dict[str, Any], out: str | Path) -> Path:
    """Write the page, and its numbers beside it as ``.json``."""
    out = Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render_html(card), encoding="utf-8", newline="\n")
    write_json(out.with_suffix(".json"), card)
    return out
