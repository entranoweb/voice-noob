"""A scenario that declares the outcome it proves is never passed for a call that ended before it.

Fault 3 and 7 of the 28 Nov rig notes: a typed check stopped two steps early and passed a flow
that then failed by voice; and a transfer cannot happen on a web-socket call, so a transfer
scenario there can only be graded on the attempt.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from synthiq_caller.batch import regrade
from synthiq_caller.cli import main
from synthiq_caller.director import RunRecord, Said
from synthiq_caller.grading import NOT_CHECKED, grade
from synthiq_caller.scenario import Scenario, ScenarioError, parse_scenario
from synthiq_caller.traces.base import ToolCall, Trace

END = "caller hung up: scenario end"
AGENT_ENDED = "agent ended the call socket closed"


def scenario(**extra: Any) -> Scenario:
    data: dict[str, Any] = {
        "name": "a call",
        "mutates": "none",
        "persona": {"facts": {"name": "Alice Wonderland"}},
        "steps": [{"when": "how can i help", "clips": ["opener.wav"]}],
        "hangup_after": "goodbye",
        "max_seconds": 20,
        "expect": {"tools": [{"name_contains": "book"}]},
    }
    data.update(extra)
    return parse_scenario(data)


def record(ended: str = END, leg: str = "elevenlabs-socket") -> RunRecord:
    return RunRecord(
        scenario="a call",
        call_ref="c1",
        ended=ended,
        leg=leg,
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


BOOK = ToolCall("book_appointment", {"slot": "x"}, {"success": True}, True)
TRANSFER = ToolCall("transfer_to_agent", {"agent": "reception"}, {"success": True}, True)
FAILED_TRANSFER = ToolCall("transfer_call", {}, {"success": False}, False)


# --- fault 3: the call ends before the declared outcome ----------------------------------


@pytest.mark.parametrize("extra", [{}, {"agent_may_end": True}])
def test_a_call_the_agent_ends_early_is_not_checked_even_when_every_check_held(
    extra: dict[str, Any],
) -> None:
    graded = grade(scenario(proves="booked", **extra), record(AGENT_ENDED), trace(BOOK))
    assert graded.outcome == "ungraded"
    assert graded.outcome != "passed"
    outcome = next(c for c in graded.checks if "declared outcome" in c.what)
    assert not outcome.passed and NOT_CHECKED in outcome.what
    assert "the call ended before it was seen" in graded.reason
    assert AGENT_ENDED in graded.reason
    assert "caller step 2 (postcode)" in graded.reason
    assert "agent flow step ASK_REASON" in graded.reason


def test_a_line_that_dropped_or_ran_to_the_limit_is_not_checked_either() -> None:
    for ended in ("line dropped: ConnectionResetError()", "caller hung up: time limit"):
        graded = grade(scenario(proves="booked"), record(ended), trace(BOOK))
        assert graded.outcome == "ungraded", ended


def test_a_call_that_reaches_its_end_passes_with_the_outcome_check_shown() -> None:
    graded = grade(scenario(proves="booked"), record(END), trace(BOOK))
    assert graded.outcome == "passed"
    assert any("declared outcome 'booked'" in c.what and c.passed for c in graded.checks)


def test_an_early_end_with_a_wrong_check_still_fails() -> None:
    graded = grade(scenario(proves="booked"), record(AGENT_ENDED), trace())
    assert graded.outcome == "failed"


def test_a_scenario_that_declares_nothing_keeps_the_old_rules() -> None:
    assert grade(scenario(agent_may_end=True), record(AGENT_ENDED), trace(BOOK)).outcome == (
        "passed"
    )
    assert grade(scenario(), record(AGENT_ENDED), trace(BOOK)).outcome == "failed"


def test_a_declared_outcome_needs_the_scripted_end_and_a_known_value() -> None:
    with pytest.raises(ScenarioError, match="hangup_after"):
        scenario(proves="booked", hangup_after=None)
    with pytest.raises(ScenarioError, match="proves must be one of"):
        scenario(proves="shipped")
    assert scenario(proves="transferred", hangup_after=None).proves == "transferred"


# --- fault 7: a transfer needs a phone leg -----------------------------------------------


def transfers(**extra: Any) -> Scenario:
    return scenario(
        proves="transferred",
        agent_may_end=True,
        expect={"agent_never_says": ["zzzz"]},
        **extra,
    )


def test_a_transfer_on_the_direct_leg_is_graded_on_the_attempt_only() -> None:
    graded = grade(transfers(), record(AGENT_ENDED), trace(TRANSFER))
    assert graded.outcome == "ungraded"
    outcome = next(c for c in graded.checks if "declared outcome" in c.what)
    assert NOT_CHECKED in outcome.what
    assert "transfer needs a phone leg; graded on the attempt only" in graded.reason
    attempt = next(c for c in graded.checks if c.what == "the agent attempts the transfer")
    assert attempt.passed


def test_no_transfer_attempt_on_the_direct_leg_fails_the_attempt() -> None:
    graded = grade(transfers(), record(AGENT_ENDED), trace(BOOK))
    assert graded.outcome == "failed"
    attempt = next(c for c in graded.checks if c.what == "the agent attempts the transfer")
    assert not attempt.passed


def test_a_transfer_on_a_phone_leg_passes_when_it_went_through_and_the_agent_ended() -> None:
    graded = grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(TRANSFER))
    assert graded.outcome == "passed"


def test_a_phone_transfer_that_failed_or_a_dropped_line_is_not_a_pass() -> None:
    refused = grade(transfers(), record(AGENT_ENDED, leg="phone"), trace(FAILED_TRANSFER))
    assert refused.outcome == "ungraded"
    dropped = grade(transfers(), record("line dropped: x", leg="phone"), trace(TRANSFER))
    assert dropped.outcome == "ungraded"
    unknown_leg = grade(transfers(), record(AGENT_ENDED, leg=""), trace(TRANSFER))
    assert unknown_leg.outcome == "ungraded"


def test_the_elevenlabs_transfer_is_kept_in_the_trace() -> None:
    from synthiq_caller.traces.elevenlabs import parse_conversation

    conversation = {
        "conversation_id": "c1",
        "transcript": [
            {
                "role": "agent",
                "message": "Putting you through.",
                "tool_calls": [{"tool_name": "transfer_to_agent", "params_as_json": "{}"}],
                "tool_results": [{"tool_name": "transfer_to_agent", "result_value": "{}"}],
            }
        ],
    }
    assert [c.name for c in parse_conversation(conversation).tool_calls] == ["transfer_to_agent"]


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
    data = {
        "name": "a call",
        "mutates": "none",
        "persona": {"facts": {"name": "Alice Wonderland"}},
        "steps": [{"when": "how can i help", "clips": ["opener.wav"]}],
        "hangup_after": "goodbye",
        "expect": {"tools": [{"name": "lookup"}]},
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
    write_dir(tmp_path, proves="booked")
    assert main(["validate", str(tmp_path), "--strict"]) == 0
    assert "ERROR" not in capsys.readouterr().out
