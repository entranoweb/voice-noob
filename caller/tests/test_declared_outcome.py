"""A scenario that declares the outcome it proves is never passed for a call that ended before it.

Fault 3 and 7 of the 28 Nov rig notes: a typed check stopped two steps early and passed a flow
that then failed by voice; and a transfer cannot happen on a web-socket call, so a transfer
scenario there can only be graded on the attempt.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from synthiq_caller.batch import regrade
from synthiq_caller.cli import main
from synthiq_caller.director import RunRecord, Said
from synthiq_caller.grading import ENDED_BEFORE_OUTCOME, NOT_CHECKED, grade
from synthiq_caller.jsonio import write_json
from synthiq_caller.report import summarise
from synthiq_caller.scenario import Scenario, ScenarioError, parse_scenario
from synthiq_caller.traces.base import ToolCall, Trace

END = "caller hung up: scenario end"
AGENT_ENDED = "agent ended the call socket closed"


def scenario(**extra: Any) -> Scenario:
    data: dict[str, Any] = {
        "name": "a call",
        "mutates": "books",
        "persona": {"facts": {"name": "Alice Wonderland"}},
        "steps": [{"when": "how can i help", "clips": ["opener.wav"]}],
        "hangup_after": "goodbye",
        "max_seconds": 20,
        "proves": "booked",
        "proves_tool": "book_appointment",
        "expect": {"tools": [{"name": "lookup", "arguments": {"q": "a"}}]},
    }
    data.update(extra)
    return parse_scenario(data)


def record(ended: str = END, leg: str = "elevenlabs-socket") -> RunRecord:
    return RunRecord(
        scenario="a call",
        call_ref="c1",
        ended=ended,
        leg=leg,
        timeline=[{"t": 0.5, "kind": "agent", "text": "Hello, how can I help?"}],
        said=[
            Said(
                t=1.0,
                step_index=2,
                field="postcode",
                intended="lumbar spine",
                clips=["x"],
                dtmf="",
                seconds=1.0,
                talk_over=False,
                answering="",
            )
        ],
    )


def trace(*calls: ToolCall) -> Trace:
    return Trace(call_ref="c1", tool_calls=list(calls), step_path=["ASK_REASON"])


LOOKUP = ToolCall("lookup", {"q": "a"}, {"success": True}, True)
BOOK = ToolCall("book_appointment", {"slot": "x"}, {"success": True}, True)
BOOK_FAILED = ToolCall("book_appointment", {"slot": "x"}, {"success": False}, False)
TRANSFER = ToolCall("transfer_call", {"to": "reception"}, {"success": True}, True)
FAILED_TRANSFER = ToolCall("transfer_call", {}, {"success": False}, False)
SUBAGENT = ToolCall("transfer_to_agent", {"agent": "billing"}, {"success": True}, True)
POLICY = ToolCall("get_transfer_policy", {}, {"success": True}, True)


# --- the outcome itself must be seen ------------------------------------------------------


def test_reaching_the_scripted_end_without_the_booking_is_not_checked_not_passed() -> None:
    graded = grade(scenario(), record(END), trace(LOOKUP))
    assert graded.outcome == "ungraded"
    outcome = next(c for c in graded.checks if "declared outcome" in c.what)
    assert not outcome.passed and NOT_CHECKED in outcome.what
    assert "the scenario stops before its declared outcome" in graded.reason


def test_a_booking_that_was_refused_is_not_evidence() -> None:
    assert grade(scenario(), record(END), trace(LOOKUP, BOOK_FAILED)).outcome == "ungraded"


def test_the_booking_tool_succeeding_and_the_scripted_end_pass() -> None:
    graded = grade(scenario(), record(END), trace(LOOKUP, BOOK))
    assert graded.outcome == "passed"
    assert any("declared outcome 'booked'" in c.what and c.passed for c in graded.checks)


def test_the_read_back_can_be_the_evidence() -> None:
    sc = scenario(
        proves_tool="",
        expect={"tools": [{"name": "lookup", "arguments": {"q": "a"}}], "read_back": {"s": "ok"}},
    )
    assert grade(sc, record(END), trace(LOOKUP), {"s": "ok"}).outcome == "passed"
    assert grade(sc, record(END), trace(LOOKUP), {"s": "no"}).outcome == "failed"
    assert grade(sc, record(END), trace(LOOKUP), None).outcome == "ungraded"


@pytest.mark.parametrize("extra", [{}, {"agent_may_end": True}])
def test_an_agent_hang_up_before_the_outcome_is_a_failure_not_a_gap(
    extra: dict[str, Any],
) -> None:
    graded = grade(scenario(**extra), record(AGENT_ENDED), trace(LOOKUP))
    assert (graded.outcome, graded.fault) == ("failed", ENDED_BEFORE_OUTCOME)
    assert "caller step 2 (postcode)" in graded.reason
    assert "agent flow step ASK_REASON" in graded.reason


def test_the_time_limit_before_the_outcome_is_a_failure() -> None:
    graded = grade(scenario(), record("caller hung up: time limit"), trace(LOOKUP))
    assert (graded.outcome, graded.fault) == ("failed", ENDED_BEFORE_OUTCOME)


COMMIT = {"success": True, "id": "a1"}


def booked_with(*calls: ToolCall) -> str:
    return grade(scenario(), record(END), trace(LOOKUP, *calls)).outcome


@pytest.mark.parametrize(
    "result",
    [{"success": False}, "Error: slot taken", "", None, {}, {"error": "slot taken"}, "failed"],
)
def test_an_ok_flag_alone_is_not_a_booking(result: Any) -> None:
    call = ToolCall("book_appointment", {"slot": "x"}, result, True)
    assert booked_with(call) == "ungraded"


@pytest.mark.parametrize(
    "result",
    [
        {"status": "error"},
        {"status": "FAILED"},
        {"status": "failure"},
        {"status": "fail"},
        {"status": "rejected"},
        {"status": "Denied"},
        {"status": "declined"},
        {"status": "unavailable"},
        {"status": "conflict"},
        {"status": "not_found"},
        {"state": "failed"},
        {"result": "rejected"},
        {"status_code": 400},
        {"status_code": 409},
        {"statusCode": 500},
        {"statusCode": "404"},
        '{"status": "error"}',
    ],
)
def test_a_reply_that_reports_failure_in_a_status_field_is_not_a_booking(result: Any) -> None:
    call = ToolCall("book_appointment", {"slot": "x"}, result, True)
    assert booked_with(call) == "ungraded"


@pytest.mark.parametrize(
    "result",
    [
        {"status": "booked", "id": "a1"},
        {"status": "ok"},
        {"status_code": 200, "id": "a1"},
        {"statusCode": 201},
        "Sorry, that slot is taken",
    ],
)
def test_other_replies_are_left_as_they_are(result: Any) -> None:
    """Prose is not read: a target whose tools answer in prose needs a tool_outcomes rule."""
    call = ToolCall("book_appointment", {"slot": "x"}, result, True)
    assert booked_with(call) == "passed"


def test_a_good_booking_then_a_failed_retry_is_not_seen() -> None:
    retry = ToolCall("book_appointment", {"slot": "y"}, {"success": False}, True)
    assert booked_with(ToolCall("book_appointment", {}, COMMIT, True), retry) == "ungraded"
    assert booked_with(retry, ToolCall("book_appointment", {}, COMMIT, True)) == "passed"


@pytest.mark.parametrize("other", ["prepare_booking", "get_booking_options", "book_appointment_x"])
def test_a_tool_whose_name_only_contains_the_name_is_not_the_commit(other: str) -> None:
    sc = scenario(
        proves_tool="book", expect={"tools": [{"name": "lookup", "arguments": {"q": "a"}}]}
    )
    done = grade(sc, record(END), trace(LOOKUP, ToolCall(other, {}, COMMIT, True)))
    assert done.outcome == "ungraded"


def test_cancel_is_not_proved_by_a_policy_lookup() -> None:
    sc = scenario(proves="cancelled", mutates="moves", proves_tool="cancel_appointment")
    policy = ToolCall("get_cancellation_policy", {}, COMMIT, True)
    assert grade(sc, record(END), trace(LOOKUP, policy)).outcome == "ungraded"


def test_a_fragment_of_a_known_tool_name_is_refused_at_load() -> None:
    names = {"tool_outcomes": {"example_v2_book": {"path": "ok", "success": ["true"]}}}
    with pytest.raises(ScenarioError, match="only part of the tool name"):
        scenario(proves_tool="book", **names)
    with pytest.raises(ScenarioError, match="not a tool name"):
        scenario(proves_tool="book.*")
    assert scenario(proves_tool="example_v2_book", **names).proves_tool == "example_v2_book"
    with pytest.raises(ScenarioError, match="only part of the tool name"):
        parse_scenario(
            {
                "name": "t",
                "mutates": "none",
                "proves": "transferred",
                "transfer_tool": "transfer",
                "steps": [{"when": "x", "clips": ["a"]}],
            },
            {"write_tools": ["transfer_call"]},
        )


def test_a_dropped_line_with_no_known_side_is_not_checked() -> None:
    graded = grade(scenario(), record("line dropped: ConnectionResetError()"), trace(LOOKUP))
    assert graded.outcome == "ungraded"
    assert "no telling whose side" in graded.reason


def test_an_agent_ending_the_call_after_the_outcome_follows_the_old_rules() -> None:
    assert grade(scenario(), record(AGENT_ENDED), trace(LOOKUP, BOOK)).outcome == "failed"
    kept = scenario(agent_may_end=True)
    assert grade(kept, record(AGENT_ENDED), trace(LOOKUP, BOOK)).outcome == "passed"


def test_a_scenario_that_declares_nothing_keeps_the_old_rules() -> None:
    plain = {"proves": "", "proves_tool": ""}
    assert grade(
        scenario(agent_may_end=True, **plain), record(AGENT_ENDED), trace(LOOKUP)
    ).outcome == ("passed")
    assert grade(scenario(**plain), record(AGENT_ENDED), trace(LOOKUP)).outcome == "failed"


def test_a_pass_rate_is_not_lifted_by_calls_the_agent_cut_short(tmp_path: Path) -> None:
    sc = scenario()
    index = 0
    for _ in range(8):
        index += 1
        graded = grade(sc, record(END), trace(LOOKUP, BOOK))
        write_json(tmp_path / f"run-{index:03d}.json", {"record": {}, "grade": graded.to_json()})
    for _ in range(2):
        index += 1
        graded = grade(sc, record(AGENT_ENDED), trace(LOOKUP))
        write_json(tmp_path / f"run-{index:03d}.json", {"record": {}, "grade": graded.to_json()})
    summary = summarise(tmp_path)
    assert (summary.passed, summary.failed, summary.ungraded) == (8, 2, 0)
    assert summary.passed / (summary.passed + summary.failed) == 0.8


# --- what a scenario may declare ----------------------------------------------------------


def test_a_declared_outcome_must_be_one_its_mutation_level_can_produce() -> None:
    with pytest.raises(ScenarioError, match="cannot produce"):
        scenario(mutates="none")
    with pytest.raises(ScenarioError, match="cannot produce"):
        scenario(proves="moved")  # mutates books
    assert scenario(proves="moved", mutates="moves").proves == "moved"
    assert scenario(mutates="unknown").proves == "booked"


@pytest.mark.parametrize("level", ["registers", "books", "moves"])
def test_none_is_refused_on_a_scenario_that_writes(level: str) -> None:
    with pytest.raises(ScenarioError, match="proves 'none'"):
        scenario(proves="none", mutates=level)
    assert scenario(proves="none", mutates="none", proves_tool="").proves == "none"


def test_a_declared_outcome_needs_the_scripted_end_the_evidence_and_a_known_value() -> None:
    with pytest.raises(ScenarioError, match="hangup_after"):
        scenario(hangup_after=None)
    with pytest.raises(ScenarioError, match="needs the evidence"):
        scenario(proves_tool="")
    with pytest.raises(ScenarioError, match="proves must be one of"):
        scenario(proves="shipped")
    booking = {"tool": "book_appointment", "weekdays": ["monday"]}
    expect = {"tools": [{"name": "lookup", "arguments": {"q": "a"}}], "booking": booking}
    assert scenario(proves_tool="", expect=expect).proves == "booked"


# --- a transfer needs the declared tool, and a phone leg ----------------------------------


def transfers(**extra: Any) -> Scenario:
    extra = {"mutates": "none", **extra}
    return scenario(
        proves="transferred",
        proves_tool="",
        transfer_tool="transfer_call",
        agent_may_end=True,
        expect={"tools": [{"name": "transfer_call"}]},
        **extra,
    )


def test_a_transfer_needs_a_declared_tool_that_is_a_real_transfer() -> None:
    with pytest.raises(ScenarioError, match="transfer_tool"):
        scenario(proves="transferred", proves_tool="", mutates="none", hangup_after=None)
    with pytest.raises(ScenarioError, match="inside the call"):
        scenario(
            proves="transferred",
            proves_tool="",
            mutates="none",
            transfer_tool="transfer_to_agent",
        )


def test_the_target_profile_can_name_the_transfer_tool() -> None:
    data = {
        "name": "t",
        "mutates": "none",
        "proves": "transferred",
        "steps": [{"when": "x", "clips": ["a"]}],
    }
    assert parse_scenario(data, {"transfer_tool": "xfer"}).transfer_tool == "xfer"


def test_a_transfer_cannot_be_proved_by_a_scenario_that_books() -> None:
    with pytest.raises(ScenarioError, match="cannot produce"):
        transfers(mutates="books")
    assert transfers(mutates="unknown").proves == "transferred"


def test_a_failed_transfer_then_a_successful_retry_passes_on_the_phone_leg() -> None:
    graded = grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(FAILED_TRANSFER, TRANSFER))
    assert graded.outcome == "passed"
    empty = ToolCall("transfer_call", {}, "", True)
    assert grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(empty)).outcome == "failed"


def test_a_transfer_on_the_direct_leg_is_graded_on_the_attempt_only() -> None:
    graded = grade(transfers(), record(AGENT_ENDED), trace(TRANSFER))
    assert graded.outcome == "ungraded"
    assert "transfer needs a phone leg; graded on the attempt only" in graded.reason
    attempt = next(c for c in graded.checks if "attempts the transfer" in c.what)
    assert attempt.passed


@pytest.mark.parametrize("leg", ["elevenlabs-socket", "phone"])
def test_the_subagent_handoff_and_a_policy_lookup_are_not_a_transfer(leg: str) -> None:
    for other in (SUBAGENT, POLICY):
        graded = grade(transfers(), record(AGENT_ENDED, leg=leg), trace(other))
        assert graded.outcome == "failed", (leg, other.name)
        attempt = next(c for c in graded.checks if "attempts the transfer" in c.what)
        assert not attempt.passed


def test_a_failed_transfer_is_a_failed_attempt_even_if_something_else_then_worked() -> None:
    graded = grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(FAILED_TRANSFER, POLICY))
    assert graded.outcome == "failed"
    assert grade(transfers(), record(AGENT_ENDED), trace(FAILED_TRANSFER)).outcome == "failed"


def test_a_declared_transfer_that_went_through_on_a_phone_leg_passes() -> None:
    graded = grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(TRANSFER))
    assert graded.outcome == "passed"


def test_a_phone_transfer_is_not_seen_without_the_agent_ending_the_call() -> None:
    assert grade(transfers(), record(END, leg="phone"), trace(TRANSFER)).outcome == "ungraded"
    dropped = grade(transfers(), record("line dropped: x", leg="phone"), trace(TRANSFER))
    assert dropped.outcome == "ungraded"
    assert grade(transfers(), record(AGENT_ENDED, leg=""), trace(TRANSFER)).outcome == "ungraded"


def test_elevenlabs_reader_shows_exactly_what_it_shows_on_main() -> None:
    """The sub-agent hand-off stays hidden from generic expectations and the write watch."""
    from synthiq_caller.traces.elevenlabs import parse_conversation

    def call(name: str) -> dict[str, Any]:
        return {"tool_name": name, "params_as_json": "{}"}

    conversation = {
        "conversation_id": "c1",
        "transcript": [
            {
                "role": "agent",
                "message": "Putting you through.",
                "tool_calls": [call("transfer_to_agent"), call("transfer_to_number")],
                "tool_results": [
                    {"tool_name": "transfer_to_agent", "result_value": "{}"},
                    {"tool_name": "transfer_to_number", "result_value": "{}"},
                ],
            }
        ],
    }
    seen = [c.name for c in parse_conversation(conversation).tool_calls]
    assert seen == ["transfer_to_number"]


# --- the leg is kept in the stored run so that regrade knows it --------------------------


def test_regrade_reads_the_leg_from_the_stored_run(tmp_path: Path) -> None:
    sc = transfers()
    rec = record(AGENT_ENDED, leg="")
    payload = {
        "scenario_file": "t.json",
        "leg": "phone",
        "record": rec.to_json(),
        "trace": trace(TRANSFER).to_json(),
        "read_back": None,
        "grade": {"scenario": "a call", "outcome": "ungraded", "checks": [], "fields": []},
    }
    (tmp_path / "run-1.json").write_text(json.dumps(payload), encoding="utf-8")
    regrade(tmp_path, [("t.json", sc)])
    stored = json.loads((tmp_path / "run-1.json").read_text(encoding="utf-8"))
    assert stored["grade"]["outcome"] == "passed"


# --- validate ----------------------------------------------------------------------------


def write_dir(tmp_path: Path, **extra: Any) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    data = {
        "name": "a call",
        "mutates": "none",
        "persona": {"facts": {"name": "Alice Wonderland"}},
        "steps": [{"when": "how can i help", "clips": ["opener.wav"]}],
        "hangup_after": "goodbye",
        "expect": {"tools": [{"name": "lookup", "arguments": {"q": "a"}}]},
        **extra,
    }
    (tmp_path / "s.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def test_validate_warns_about_no_proves_and_strict_makes_it_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_dir(tmp_path)
    assert main(["validate", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "proves" in out
    assert main(["validate", str(tmp_path), "--strict"]) == 1
    out = capsys.readouterr().out
    assert "ERROR: s.json: no `proves`" in out


def test_validate_strict_passes_a_scenario_that_says_what_it_proves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_dir(tmp_path, proves="none")
    assert main(["validate", str(tmp_path), "--strict"]) == 0
    assert "ERROR" not in capsys.readouterr().out


def test_validate_reports_none_on_a_scenario_that_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_dir(tmp_path, mutates="books", proves="none")
    assert main(["validate", str(tmp_path)]) != 0
    assert "proves 'none'" in capsys.readouterr().out


ENTRY = "import sys; from synthiq_caller.cli import main; sys.exit(main(sys.argv[1:]))"


def run_validate(
    tmp_path: Path, *, strict: bool = False, **extra: Any
) -> "subprocess.CompletedProcess[str]":
    write_dir(tmp_path, **extra)
    argv = [sys.executable, "-c", ENTRY, "validate", str(tmp_path)]
    return subprocess.run(
        [*argv, *(["--strict"] if strict else [])], capture_output=True, text=True, check=False
    )


def test_validate_exit_codes_are_the_real_process_codes(tmp_path: Path) -> None:
    """The process exit status itself, not a pipe's."""
    assert run_validate(tmp_path / "a").returncode == 0  # no proves: a warning only
    no_proves = run_validate(tmp_path / "b", strict=True)
    assert no_proves.returncode == 1 and "no `proves`" in no_proves.stdout
    for strict in (False, True):
        bad = run_validate(tmp_path / f"c{strict}", strict=strict, mutates="books", proves="none")
        assert bad.returncode == 1 and "proves 'none'" in bad.stdout
    books = run_validate(
        tmp_path / "d", mutates="books", proves="transferred", transfer_tool="transfer_call"
    )
    assert books.returncode == 1 and "cannot produce" in books.stdout
