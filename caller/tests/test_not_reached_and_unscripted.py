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
from synthiq_caller.report import fail_under_exit, gate_reading, render, summarise
from synthiq_caller.scorecard import build, render_html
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


def test_a_call_in_which_the_agent_never_spoke_is_not_reached() -> None:
    silent = record("caller hung up: time limit", timeline=[])
    result = grade(scenario(), silent, trace(CHECK))
    assert (result.outcome, result.cause) == ("not_reached", "agent never spoke")
    assert "never spoke" in result.reason and "time limit" in result.reason
    # The same ending after the agent spoke is judged as before.
    spoke = record("caller hung up: time limit", timeline=[{"kind": "agent", "text": "Hello"}])
    assert grade(scenario(), spoke, trace(CHECK)).outcome == "failed"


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
    assert (card["ungraded"], card["void"], card["unscripted"]) == (1, 1, 1)
    assert card["classes"]["not_reached"] == 2 and card["classes"]["unscripted"] == 1
    assert card["unscripted_words"] == {"c": [WORDS]}
    by = {s["scenario"]: s for s in card["scenarios"]}
    assert by["b"]["not_reached"] == 2 and by["b"]["graded"] == 0 and by["b"]["ungraded"] == 0
    assert by["c"]["unscripted"] == 1 and by["d"]["void"] == 1 and by["e"]["ungraded"] == 1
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
    cli.main(["gate", str(out)])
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
    assert "NOT ENOUGH CALLS" in text and "none of the 61 placed call(s) was reached" in text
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
