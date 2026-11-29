"""Calls that were not reached, and questions the scenario could not answer.

Two classes that are neither a pass nor a failure and are not "ungraded" (which is
"NOT CHECKED"): a call that never connected or in which the agent never spoke
(``not_reached``), and a call in which the agent asked something the scenario has no answer
to (``unscripted``). Every summary shows reached, graded and passed, and the not-reached count.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_post_merge_review import CHECK, FAST, bank, record, scenario, trace  # noqa: F401

from synthiq_caller import acceptance, cli
from synthiq_caller.clips import ClipBank
from synthiq_caller.compare import (
    compare,
    load_baseline,
    make_baseline,
    render_comparison,
)
from synthiq_caller.director import Director
from synthiq_caller.grading import grade
from synthiq_caller.jsonio import write_json
from synthiq_caller.legs.fake import AgentLine, FakeLeg
from synthiq_caller.report import Summary, fail_under_exit, gate_reading, render, summarise
from synthiq_caller.scorecard import build, render_html
from synthiq_caller.traces.base import Trace
from synthiq_caller.upload import build_bundle

WORDS = "Which side do you part your hair on, left or right?"


def stored(
    directory: Path,
    index: int,
    scenario_name: str,
    outcome: str,
    *,
    cause: str = "",
    words: list[str] | None = None,
    old: bool = False,
) -> None:
    """One run file. ``old`` omits the fields this change added, as a file from before has none."""
    grade_: dict[str, Any] = {
        "scenario": scenario_name,
        "outcome": outcome,
        "checks": [{"what": "tool 'book' is called", "passed": outcome == "passed"}],
        "fields": [],
        "fault": {"failed": "agent", "void": "rig", "unscripted": "scenario"}.get(outcome, ""),
        "reason": {
            "not_reached": f"the call never connected: {cause}",
            "unscripted": f"the agent asked something the scenario has no answer to: {words}",
        }.get(outcome, ""),
    }
    if not old:
        grade_["cause"] = cause
        grade_["unscripted"] = words or []
    write_json(
        directory / f"run-{index:03d}.json",
        {
            "scenario_file": f"{scenario_name}.json",
            "record": {"scenario": scenario_name, "call_ref": "c", "timeline": [], "said": []},
            "trace": {"call_ref": "c", "tool_calls": [], "step_path": ["S1"], "termination": ""},
            "trace_error": "",
            "labels_unverified": [],
            "synthetic_clips": [],
            "states_expectations": True,
            "grade": grade_,
        },
    )


def batch_of(root: Path, outcomes: list[tuple[str, str]], name: str = "d", **extra: Any) -> Path:
    out = root / name
    out.mkdir(parents=True)
    for index, (scenario_name, outcome) in enumerate(outcomes, start=1):
        cause = "never connected" if outcome == "not_reached" else ""
        words = [WORDS] if outcome == "unscripted" else None
        stored(out, index, scenario_name, outcome, cause=cause, words=words, **extra)
    write_json(out / "batch.json", {"ran": len(outcomes), "blocked": []})
    return out


MIXED = [
    ("a", "passed"), ("a", "passed"), ("a", "failed"),
    ("b", "not_reached"), ("b", "not_reached"),
    ("c", "unscripted"), ("d", "void"), ("e", "ungraded"),
]  # fmt: skip


# --- grading ----------------------------------------------------------------------------------


def test_a_call_nobody_answered_is_not_reached_with_its_reason_and_no_fault() -> None:
    result = grade(scenario(), record("not answered: ConnectionRefusedError('busy')"), None)
    assert (result.outcome, result.cause) == ("not_reached", "never connected")
    assert result.fault == "" and "busy" in result.reason


ENDINGS = [
    "agent ended the call",
    "line dropped: socket closed",
    "closed: 1006",
    "caller hung up: time limit",
]


def test_a_call_in_which_a_read_trace_shows_no_agent_is_not_reached() -> None:
    empty = Trace(call_ref="c1")  # read, and holds no line, no tool call and no step
    for ended in ENDINGS:
        result = grade(scenario(), record(ended, timeline=[]), empty)
        assert (result.outcome, result.cause) == ("not_reached", "agent never spoke"), ended
        assert result.fault == "" and "never spoke" in result.reason
    # The same ending after the rig heard the agent is judged as before.
    spoke = record("caller hung up: time limit", timeline=[{"kind": "agent", "text": "Hello"}])
    assert grade(scenario(), spoke, empty).outcome == "failed"


def test_any_tool_call_or_step_in_the_trace_means_the_agent_was_reached() -> None:
    # Reviewer repro: no timeline at all, but the agent's own trace shows it working.
    shown = [
        Trace(call_ref="c1", tool_calls=[CHECK], step_path=["S1"]),
        Trace(call_ref="c1", tool_calls=[CHECK]),
        Trace(call_ref="c1", step_path=["S1"]),
    ]
    for ended in ENDINGS:
        for seen in shown:
            result = grade(scenario(), record(ended, timeline=[]), seen)
            assert result.outcome != "not_reached", (ended, seen)
    result = grade(scenario(), record("agent ended the call", timeline=[]), shown[0])
    assert result.outcome == "failed"


def test_without_a_trace_a_silent_agent_cannot_be_told_from_an_unread_trace() -> None:
    # No trace and nothing heard by the rig: not evidence the agent did not answer, so the
    # grading is main's: a call that ended early leaving no trace is a failure, not a gap.
    for ended in ENDINGS:
        result = grade(scenario(), record(ended, timeline=[]), None)
        assert result.outcome != "not_reached", ended
    early = grade(scenario(), record("agent ended the call", timeline=[]), None)
    assert (early.outcome, early.fault) == ("failed", "unknown")


def test_an_unscripted_question_on_a_call_whose_checks_all_held_is_not_a_pass() -> None:
    asked = record(unanswered=[WORDS])
    result = grade(scenario(), asked, trace(CHECK))
    assert result.outcome == "unscripted" and result.fault == "scenario"
    assert result.unscripted == [WORDS] and WORDS in result.reason
    assert "fix the scenario" in result.reason.lower()
    # Without the unanswered question the same call passes.
    assert grade(scenario(), record(), trace(CHECK)).outcome == "passed"


# --- every summary ----------------------------------------------------------------------------


def test_report_shows_reached_graded_passed_and_the_not_reached_count(tmp_path: Path) -> None:
    summary = summarise(batch_of(tmp_path, MIXED))
    assert (summary.runs, summary.reached, summary.graded, summary.passed) == (8, 6, 3, 2)
    assert (summary.not_reached, summary.unscripted, summary.void, summary.ungraded) == (2, 1, 1, 1)
    text = render(summary)
    assert "reached 6, graded 3, passed 2" in text and "not reached 2" in text
    assert "NOT REACHED: 2 of 8 (never connected 2)" in text
    assert "UNSCRIPTED QUESTIONS: 1" in text and "fix the scenario" in text
    assert f"'{WORDS}'" in text
    assert "unscripted 1" in text
    assert "of graded:    2 of 3" in text


def test_scorecard_splits_the_lumped_ungraded_key(tmp_path: Path) -> None:
    card = build([batch_of(tmp_path, MIXED)])
    assert (card["reached"], card["graded"], card["passed"], card["not_reached"]) == (6, 3, 2, 2)
    assert card["attempted"] == 8
    # "ungraded" keeps its old meaning (ungraded + void + ungradeable); the split is new keys.
    assert (card["ungraded"], card["ungraded_only"], card["void"], card["unscripted"]) == (
        2, 1, 1, 1,
    )  # fmt: skip
    assert card["classes"]["not_reached"] == 2 and card["classes"]["unscripted"] == 1
    assert card["unscripted_words"] == {"c": [WORDS]}
    by = {s["scenario"]: s for s in card["scenarios"]}
    assert by["b"]["not_reached"] == 2 and by["b"]["graded"] == 0 and by["b"]["ungraded"] == 0
    assert by["c"]["unscripted"] == 1 and by["d"]["void"] == 1 and by["e"]["ungraded_only"] == 1
    page = render_html(card)
    assert "2 of 3 graded" in page and "Not reached" in page and WORDS in page


def test_8_passed_2_not_reached_0_failed_is_8_of_8_graded_and_the_gate_uses_8(
    tmp_path: Path,
) -> None:
    out = batch_of(tmp_path, [("a", "passed")] * 8 + [("a", "not_reached")] * 2)
    summary = summarise(out)
    assert (summary.reached, summary.graded, summary.passed, summary.runs) == (8, 8, 8, 10)
    assert "of graded:    8 of 8" in render(summary)
    read = gate_reading(summary, 0.95, 0.95)
    assert (read.counted, read.passed, read.attempted, read.not_reached) == (8, 8, 10, 2)
    assert read.by_call.startswith("8 of 8 shows")
    assert read.not_reached_share == pytest.approx(0.2) and read.warnings
    assert "2 of 10 attempted" in read.warnings[0] and "8 that were reached" in read.warnings[0]
    # Not reached is not "unjudged": 0 void, ungraded, ungradeable.
    assert read.unjudged == 0
    # A rate threshold counts the 8, not the 10.
    assert "8 of 8 calls passed" in fail_under_exit(summary, 90)[1]


def test_gate_prints_the_counts_and_warns_above_the_threshold_but_does_not_fail_on_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = batch_of(tmp_path, [("a", "passed")] * 7 + [("a", "not_reached")] * 3)
    cli.main(["gate", str(out), "--min-reached", "0.7"])
    text = capsys.readouterr().out
    assert "reached 7; graded 7; passed 7; counted 7" in text
    assert "Not reached: 3" in text
    assert "warning: 3 of 10 attempted call(s) were not reached (30%)" in text
    # The warning is not a refusal: with enough calls the claim is still judged on those reached.
    assert (
        "NOT met: " not in text.split("warning:")[1]
        or "not reached" not in text.split("NOT met:")[-1]
    )


def test_an_all_not_reached_batch_is_not_enough_calls_never_met(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = batch_of(tmp_path, [("a", "not_reached")] * 61)
    assert cli.main(["gate", str(out), "--max-unjudged", "1"]) == 1
    text = capsys.readouterr().out
    assert "NOT ENOUGH CALLS: none of 61 calls were reached" in text
    assert (
        "NOT met" not in text
        and "failure" not in text
        and "not judged" not in text.split("NOT ENOUGH CALLS")[1]
    )
    found = acceptance.build([out], generated="2026-11-28 09:00 UTC", allow_no_manifest=True)
    assert found["verdict"] == acceptance.NOT_ENOUGH and found["gate"]["met"] is False
    assert found["counts"]["not_reached"] == 61 and found["counts"]["reached"] == 0


def test_acceptance_states_what_not_reached_calls_do_to_the_claim(tmp_path: Path) -> None:
    out = batch_of(tmp_path, [("a", "passed")] * 59 + [("a", "not_reached")] * 3)
    found = acceptance.build([out], generated="2026-11-28 09:00 UTC", allow_no_manifest=True)
    counts = found["counts"]
    assert (counts["reached"], counts["graded"], counts["passed"], counts["not_reached"]) == (
        59, 59, 59, 3,
    )  # fmt: skip
    assert found["not_reached"]["warned"] is False  # 3 of 62 is under the threshold
    assert "claim is about the 59 calls that were reached" in found["not_reached"]["affects_claim"]
    assert "3 of 62 attempted" in found["verdict_reason"]
    text = acceptance.render_html(found)
    assert "Not reached" in text and "Effect on the claim" in text
    heavy = batch_of(tmp_path, [("a", "passed")] * 59 + [("a", "not_reached")] * 30, name="e")
    warned = acceptance.build([heavy], generated="2026-11-28 09:00 UTC", allow_no_manifest=True)
    assert warned["not_reached"]["warned"] is True and "find out why" in acceptance.render_html(
        warned
    )


def test_acceptance_lists_the_unscripted_words_per_scenario(tmp_path: Path) -> None:
    out = batch_of(tmp_path, MIXED)
    found = acceptance.build([out], generated="2026-11-28 09:00 UTC", allow_no_manifest=True)
    assert found["unscripted_words"] == {"c": [WORDS]}
    assert WORDS in acceptance.render_html(found)


def test_compare_shows_not_reached_beside_the_baseline_and_the_old_baseline_says_unrecorded(
    tmp_path: Path,
) -> None:
    summary = summarise(batch_of(tmp_path, MIXED))
    baseline = make_baseline(summary)
    assert baseline.not_reached == 2
    text = render_comparison(baseline, compare(baseline, summary), summary)
    assert "not reached (in no count below): before 2, now 2 of 8 attempted" in text
    assert "6 reached, 3 graded, 2 passed" in text
    old = tmp_path / "old.json"
    data = baseline.to_json()
    del data["not_reached"]
    write_json(old, data)
    loaded = load_baseline(old)
    assert loaded.not_reached is None
    assert "before not recorded" in render_comparison(loaded, compare(loaded, summary), summary)
    # Not-reached calls are in no scenario's [passed, graded].
    assert baseline.scenarios["b"] == [0, 0]


def test_the_upload_summary_carries_the_counts(tmp_path: Path) -> None:
    out = batch_of(tmp_path, MIXED)
    bundle = build_bundle(out, target_label="a test target")
    sent = bundle["summary"]
    assert (sent["not_reached"], sent["unscripted"], sent["runs"]) == (2, 1, 8)
    assert (sent["reached"], sent["graded"]) == (6, 3)
    assert sent["unscripted_words"] == {"c": [WORDS]}


# --- old files --------------------------------------------------------------------------------


def test_run_files_from_before_the_new_fields_load_and_count_as_they_did(tmp_path: Path) -> None:
    old = [("a", "passed"), ("a", "failed"), ("b", "void"), ("c", "ungraded"), ("d", "ungradeable")]
    out = batch_of(tmp_path, old, old=True)
    summary = summarise(out)
    assert (summary.runs, summary.passed, summary.failed) == (5, 1, 1)
    assert (summary.void, summary.ungraded, summary.ungradeable) == (1, 1, 1)
    assert (summary.not_reached, summary.unscripted, summary.reached, summary.graded) == (
        0,
        0,
        5,
        2,
    )
    card = build([out])
    assert (card["passed"], card["graded"], card["not_reached"]) == (1, 2, 0)
    read = gate_reading(summary, 0.95, 0.95)
    assert read.counted == 4  # void left out, as before
    # A call the old rig stored as "failed, unknown, not answered" stays a failure until regraded.
    out2 = tmp_path / "o2"
    out2.mkdir()
    stored(out2, 1, "a", "failed", old=True)
    assert summarise(out2).failed == 1


# --- the agent's words are captured -----------------------------------------------------------


async def test_the_unanswered_words_are_the_agents_own_not_a_placeholder(bank: ClipBank) -> None:  # noqa: F811
    leg = FakeLeg([AgentLine(WORDS, patience_s=0.8)])
    done = await Director(scenario(), leg, bank, turn_settings=FAST).run()
    assert done.unanswered == [WORDS]
    result = grade(scenario(), done, None)
    assert result.outcome == "unscripted" and result.unscripted == [WORDS]
    assert json.loads(json.dumps(result.to_json()))["unscripted"] == [WORDS]


# --- review findings --------------------------------------------------------------------------


def test_an_unscripted_question_does_not_hide_a_failed_agent_check() -> None:
    asked = record(unanswered=[WORDS])
    wrong = grade(scenario(), asked, trace())  # the tool the scenario expects was never called
    assert (wrong.outcome, wrong.fault) == ("failed", "agent")
    assert wrong.unscripted == [WORDS], "the words are still recorded"
    # Only a call that would otherwise pass becomes unscripted.
    assert grade(scenario(), asked, trace(CHECK)).outcome == "unscripted"


def test_the_words_of_a_failed_call_are_listed_with_the_scenario_to_fix(tmp_path: Path) -> None:
    out = tmp_path / "d"
    out.mkdir()
    stored(out, 1, "a", "failed", words=[WORDS])
    stored(out, 2, "b", "unscripted", words=["What is your shoe size?"])
    write_json(out / "batch.json", {"ran": 2, "blocked": []})
    summary = summarise(out)
    assert (summary.failed, summary.unscripted) == (1, 1)
    assert summary.unscripted_words() == {"a": [WORDS], "b": ["What is your shoe size?"]}
    text = render(summary)
    assert WORDS in text and "shoe size" in text and "fix the scenario" in text
    assert build([out])["unscripted_words"]["a"] == [WORDS]


def test_a_gate_with_only_void_and_not_reached_calls_claims_no_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = batch_of(tmp_path, [("a", "void"), ("b", "not_reached"), ("b", "not_reached")])
    assert cli.main(["gate", str(out)]) == 1
    text = capsys.readouterr().out
    assert "NOT ENOUGH CALLS" in text and "failure" not in text
    assert "NOT met: 100% of what was attempted" not in text


def test_the_fail_under_path_prints_the_not_reached_warning() -> None:
    summary = Summary(runs=10, passed=6, not_reached=4)  # 40% not reached
    code, text = fail_under_exit(summary, 95, min_reached=0.5)
    assert code == 0, "with the reached share allowed, the exit code is the threshold's alone"
    assert "warning: 4 of 10 calls were not reached (40%" in text
    assert "warning" not in fail_under_exit(Summary(runs=10, passed=9, not_reached=1), 95)[1]


def test_the_scorecard_keeps_the_old_meaning_of_ungraded_and_adds_the_split(
    tmp_path: Path,
) -> None:
    out = batch_of(tmp_path, [("a", "void"), ("a", "ungradeable"), ("a", "ungraded")] + MIXED)
    card = build([out])
    # Old contract: ungraded = ungraded + void + ungradeable, by card and by scenario.
    assert card["ungraded"] == 5  # void 2 + ungradeable 1 + ungraded 2
    assert card["ungraded_only"] == 2 and card["classes"]["ungraded"] == 2
    assert card["unscripted"] == 1 and card["not_reached"] == 2
    scenario_a = next(row for row in card["scenarios"] if row["scenario"] == "a")
    assert scenario_a["ungraded"] == 3 and scenario_a["ungraded_only"] == 1


# --- an unanswered question and what the agent then did not do ---------------------------------

from synthiq_caller.director import Said  # noqa: E402
from synthiq_caller.traces.base import ToolCall  # noqa: E402

STALLED_AT = 10.0


def asked_at(t: float = STALLED_AT) -> list[dict[str, Any]]:
    return [
        {"t": 0.5, "kind": "agent", "text": "Hello, how can I help?"},
        {"t": t, "kind": "unanswered", "agent": WORDS},
    ]


def said_field(name: str, t: float) -> Said:
    return Said(t, 1, name, "value", ["x.wav"], "", 0.2, False, "asked")


def stalled_call(**extra: Any) -> Any:
    return record("agent ended the call", unanswered=[WORDS], timeline=asked_at(), **extra)


def test_an_absence_after_the_first_unanswered_question_is_the_scenarios_fault() -> None:
    # No tool was called: the expected check never happened, and the caller still had
    # three scripted answers to give when the question came.
    open_ended = scenario(hangup_after=None)
    result = grade(open_ended, stalled_call(), trace())
    assert (result.outcome, result.fault) == ("unscripted", "scenario")
    assert result.unscripted == [WORDS] and "fix the scenario" in result.reason.lower()
    assert any(not c.passed for c in result.checks)  # the absence is still on the record


def test_something_the_agent_did_wrong_is_still_failed_with_the_words_listed() -> None:
    open_ended = scenario(
        hangup_after=None, expect={"tools": [{"name": "patient_check", "arguments": {"x": "1"}}]}
    )
    wrong_values = ToolCall("patient_check", {"x": "2"}, {"success": True}, True)
    result = grade(open_ended, stalled_call(), trace(wrong_values))
    assert (result.outcome, result.fault) == ("failed", "agent")
    assert result.unscripted == [WORDS]
    forbidden = scenario(hangup_after=None, expect={"tools": [{"name": "book", "called": False}]})
    booked = ToolCall("book", {}, {"success": True}, True)
    assert grade(forbidden, stalled_call(), trace(booked)).fault == "agent"
    # Called, but it did not succeed: that is the tool refusing, not an absence.
    refused = ToolCall("patient_check", {}, {"success": False}, False)
    result = grade(scenario(hangup_after=None), stalled_call(), trace(refused))
    assert (result.outcome, result.fault) == ("failed", "agent")


def test_an_absence_due_before_the_first_unanswered_question_is_still_failed() -> None:
    open_ended = scenario(hangup_after=None, expect={"fields": ["postcode"]})
    # The caller had said the postcode, and every other scripted answer, before the question
    # (said.t 1-3, question at 10), so the agent had it and never used it.
    said = [
        said_field(n, t) for n, t in (("phone", 1.0), ("postcode", 2.0), ("date_of_birth", 3.0))
    ]
    result = grade(open_ended, stalled_call(said=said), trace())
    assert (result.outcome, result.fault) == ("failed", "agent")
    assert result.unscripted == [WORDS]
    # Said before the question while another answer was still to come: the field's absence
    # is due before, the tool's is not.
    partly = [said_field("postcode", 2.0)]
    result = grade(open_ended, stalled_call(said=partly), trace(CHECK))
    assert (result.outcome, result.fault) == ("failed", "agent")


def test_when_the_order_cannot_be_established_the_call_is_failed_and_says_so() -> None:
    open_ended = scenario(hangup_after=None)
    no_time = record(
        "agent ended the call",
        unanswered=[WORDS],
        timeline=[{"kind": "unanswered", "agent": WORDS}],
    )
    result = grade(open_ended, no_time, trace())
    assert (result.outcome, result.fault) == ("failed", "agent")
    assert "order of events could not be established" in result.reason
    assert result.unscripted == [WORDS]
