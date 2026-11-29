"""A "never" check holds only on evidence (lane PC12).

"Nothing bad happened" on an empty or unread trace, or with no agent turn heard, is not a
pass: the check could not be made. A scenario made only of such checks is graded
``ungraded``, and the reason names what was missing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from test_post_merge_review import CHECK, record, scenario, trace

from synthiq_caller.director import RunRecord
from synthiq_caller.grading import NOT_CHECKED, Grade, grade
from synthiq_caller.jsonio import write_json
from synthiq_caller.report import summarise
from synthiq_caller.traces.base import Trace

NEVER_TOOL: dict[str, Any] = {"tools": [{"name_contains": "cancel", "called": False}]}
NEVER_SAYS: dict[str, Any] = {"agent_never_says": ["diagnos"]}
BOTH: dict[str, Any] = {**NEVER_TOOL, **NEVER_SAYS}


def graded(expect: dict[str, Any], rec: RunRecord, tr: Trace | None) -> Grade:
    return grade(scenario(expect=expect), rec, tr)


def silent_record() -> RunRecord:
    return record(timeline=[{"t": 0.5, "kind": "caller", "text": "hello"}])


def test_negative_only_with_an_empty_non_final_trace_is_not_passed() -> None:
    result = graded(BOTH, record(), Trace(call_ref="c1"))
    assert result.outcome == "ungraded"
    assert NOT_CHECKED in result.reason
    assert "not final" in result.reason


def test_never_calls_tool_with_an_empty_final_trace_and_no_agent_heard_is_not_passed() -> None:
    result = graded(NEVER_TOOL, silent_record(), Trace(call_ref="c1", final=True))
    assert result.outcome == "ungraded"
    assert "no agent turn was heard" in result.reason


def test_never_says_with_no_agent_turns_heard_is_not_passed() -> None:
    result = graded(NEVER_SAYS, silent_record(), trace(final=True))
    assert result.outcome == "ungraded"
    assert "no agent turn was heard" in result.reason
    assert not any(c.passed for c in result.checks)


def test_never_calls_tool_on_a_non_final_trace_is_not_passed() -> None:
    result = graded(NEVER_TOOL, record(), trace())
    assert result.outcome == "ungraded"
    assert "not final" in result.reason


def test_negative_only_with_good_evidence_passes() -> None:
    result = graded(BOTH, record(), trace(final=True))
    assert result.outcome == "passed"
    assert all(c.passed for c in result.checks)


def test_a_final_empty_trace_where_the_agent_spoke_still_passes_a_never_called_check() -> None:
    # No tool ran, and that is a fact about a call the agent took part in.
    assert graded(NEVER_TOOL, record(), Trace(call_ref="c1", final=True)).outcome == "passed"


def test_a_forbidden_phrase_still_fails_without_any_other_evidence() -> None:
    rec = record(timeline=[{"t": 0.5, "kind": "agent", "text": "That sounds like a diagnosis."}])
    result = graded(NEVER_SAYS, rec, Trace(call_ref="c1"))
    assert result.outcome == "failed"


def test_a_forbidden_tool_call_still_fails_on_a_non_final_trace() -> None:
    cancel = CHECK.__class__("cancel_appointment", {}, {"success": True}, True)
    result = graded(NEVER_TOOL, record(), trace(cancel))
    assert result.outcome == "failed"


def test_mixed_scenario_with_evidence_is_unchanged() -> None:
    expect = {"tools": [{"name_contains": "check"}, *NEVER_TOOL["tools"]], **NEVER_SAYS}
    assert graded(expect, record(), trace(CHECK, final=True)).outcome == "passed"


def test_mixed_scenario_failing_positive_check_still_fails_on_an_empty_trace() -> None:
    expect = {"tools": [{"name_contains": "check"}, *NEVER_TOOL["tools"]]}
    assert graded(expect, record(), Trace(call_ref="c1")).outcome == "failed"


def test_an_ungraded_negative_only_call_never_adds_to_passed(tmp_path: Path) -> None:
    rec, tr = record(), Trace(call_ref="c1")
    result = graded(BOTH, rec, tr)
    write_json(
        tmp_path / "run-001.json",
        {"record": rec.to_json(), "trace": tr.to_json(), "grade": result.to_json()},
    )
    summary = summarise(tmp_path)
    assert (summary.runs, summary.passed, summary.ungraded) == (1, 0, 1)
    assert result.reason in [e.reason for e in summary.excluded]


def test_blank_agent_lines_are_not_a_heard_turn() -> None:
    blank_trace = Trace(call_ref="c1", final=True, agent_lines=["", "   "])
    blank_rig = record(timeline=[{"t": 0.5, "kind": "agent", "text": " "}])
    for rec, tr in (
        (record(timeline=[]), blank_trace),
        (blank_rig, Trace(call_ref="c1", final=True)),
    ):
        result = graded(NEVER_SAYS, rec, tr)
        assert result.outcome == "ungraded"
        assert "no agent turn was heard" in result.reason


def test_a_blank_agent_line_does_not_make_an_empty_call_reached() -> None:
    from synthiq_caller.grading import agent_unheard

    assert agent_unheard(record(timeline=[]), Trace(call_ref="c1", agent_lines=[""]))
    blank = record(timeline=[{"t": 0.5, "kind": "agent", "text": ""}])
    assert agent_unheard(blank, Trace(call_ref="c1"))


def test_a_final_trace_with_only_another_tool_call_is_evidence_for_never_calls() -> None:
    # Kept on purpose: the trace shows a call that took place, with no agent turn heard.
    other = CHECK.__class__("lookup_hours", {}, {"success": True}, True)
    rec = record(timeline=[])
    assert graded(NEVER_TOOL, rec, trace(other, final=True)).outcome == "passed"
