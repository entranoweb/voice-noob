"""The booked values come from the whole-named booking tool, and from nowhere else.

A prepare or lookup tool whose name contains the booking tool's name used to supply the
date and time when the commit failed, so the checks passed for an appointment never written.
"""

from typing import Any

import pytest

from synthiq_caller.grading import booking_checks
from synthiq_caller.scenario import BookingExpectation, ScenarioError, parse_scenario
from synthiq_caller.traces.base import ToolCall, Trace

BOOK = "example_v2_book"
START = {"start": "2026-07-01T09:00:00+01:00"}  # a Wednesday morning
WANT = BookingExpectation(tool=BOOK, weekdays=("wednesday",), time_from="08:00", time_to="10:00")


def trace(*calls: ToolCall) -> Trace:
    return Trace(call_ref="c1", tool_calls=list(calls), step_path=[])


PREPARE = ToolCall(f"{BOOK}_prepare", {}, START, True)
LOOKUP = ToolCall("example_v2_lookup_slots", {}, START, True)


def all_pass(booking: BookingExpectation, *calls: ToolCall) -> bool:
    got = booking_checks(booking, trace(*calls), None, {})
    return bool(got) and all(c.passed for c in got)


def test_a_failed_commit_does_not_borrow_the_time_from_a_prepare_tool() -> None:
    failed = ToolCall(BOOK, {}, {"error": "slot taken"}, False)
    assert not all_pass(WANT, PREPARE, failed)
    assert not any(c.passed for c in booking_checks(WANT, trace(PREPARE, failed), None, {}))


def test_a_commit_that_answers_success_false_is_not_the_booking() -> None:
    refused = ToolCall(BOOK, {"start": START["start"]}, {"success": False}, True)
    assert not all_pass(WANT, LOOKUP, refused)


def test_a_good_commit_then_a_failed_retry_is_not_the_booking() -> None:
    good = ToolCall(BOOK, {"start": START["start"]}, {"success": True}, True)
    retry = ToolCall(BOOK, {"start": "2026-07-01T09:30:00+01:00"}, {"success": False}, True)
    assert not all_pass(WANT, good, retry)
    assert all_pass(WANT, retry, good)


def test_a_succeeding_commit_is_the_booking() -> None:
    good = ToolCall(BOOK, {"start": START["start"]}, {"success": True}, True)
    assert all_pass(WANT, PREPARE, good)


def test_the_reason_says_why_the_value_is_unknown() -> None:
    failed = ToolCall(BOOK, {}, {"error": "slot taken"}, False)
    text = " ".join(c.what for c in booking_checks(WANT, trace(PREPARE, failed), None, {}))
    assert "the booking tool 'example_v2_book' did not succeed" in text
    assert "a value from another tool is not the booking" in text


def test_a_fragment_is_refused_at_load() -> None:
    names = {"tool_outcomes": {BOOK: {"path": "ok", "success": ["true"]}}}
    with pytest.raises(ScenarioError, match="only part of the tool name"):
        parse_scenario(scenario_data("example_v2", names))
    with pytest.raises(ScenarioError, match="not a tool name"):
        parse_scenario(scenario_data("book.*", {}))
    assert parse_scenario(scenario_data(BOOK, names)).expect.booking.tool == BOOK


def scenario_data(tool: str, extra: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": "t",
        "mutates": "books",
        "steps": [{"when": "x", "clips": ["a"]}],
        "expect": {"booking": {"tool": tool, "weekdays": ["wednesday"]}},
        **extra,
    }


def test_with_no_tool_named_agreeing_tools_still_supply_the_value() -> None:
    loose = BookingExpectation(weekdays=("wednesday",))
    assert all_pass(loose, ToolCall("a_tool", {}, START, True), PREPARE)
    # tools that disagree leave it unknown, as before
    other = ToolCall("b_tool", {}, {"start": "2026-07-02T09:00:00+01:00"}, True)
    assert not all_pass(loose, PREPARE, other)
