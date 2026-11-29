"""ElevenLabs transcript shapes as the elevenlabs-python SDK types declare them.

Fixtures here are HAND-BUILT from the SDK's pydantic models (not captures; ids and text are
invented), because the recorded conversations predate these shapes:

* ``AgentMetadata`` (agent_metadata.py) holds ``workflow_node_id``; the transcript-turn model
  (conversation_history_transcript_common_model_output.py) declares no such field.
* A ``type: "workflow"`` tool result (``..._workflow_tools_result_common_model_output.py``)
  has a required string ``result_value`` AND an optional structured ``result``
  (``WorkflowToolResponseModelOutput``: ``steps``), so a reader of ``result_value`` alone
  can see no steps.

https://github.com/elevenlabs/elevenlabs-python/tree/main/src/elevenlabs/types
"""

import json
from typing import Any

from synthiq_caller import grading
from synthiq_caller.traces import elevenlabs

STEPS: list[dict[str, Any]] = [
    {"type": "edge", "edge_id": "e1", "target_node_id": "node-b"},
    {
        "type": "nested_tools",
        "node_id": "node-b",
        "requests": [
            {"request_id": "r1", "tool_name": "lookup_slot", "params_as_json": '{"day": "mon"}'}
        ],
        "results": [
            {
                "request_id": "r1",
                "tool_name": "lookup_slot",
                "result_value": '{"status": "success", "slots": 2}',
                "is_error": False,
            }
        ],
    },
]


def turn(node_in_metadata: bool, results: list[dict[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {
        "role": "agent",
        "message": "Let me check.",
        "time_in_call_secs": 4,
        "agent_metadata": {"agent_id": "agent-a", "workflow_node_id": "node-a"}
        if node_in_metadata
        else {"agent_id": "agent-a"},
        "tool_results": results,
    }
    return data


def workflow_result(**fields: Any) -> dict[str, Any]:
    base = {
        "type": "workflow",
        "request_id": "w1",
        "tool_name": "notify_condition_1_met",
        "is_error": False,
        "tool_has_been_called": True,
    }
    return {**base, **fields}


def conversation(*turns: dict[str, Any]) -> dict[str, Any]:
    return {"conversation_id": "conv-sdk", "status": "done", "transcript": list(turns)}


def test_workflow_node_id_is_read_from_agent_metadata() -> None:
    trace = elevenlabs.parse_conversation(conversation(turn(True, [])))
    assert trace.step_path == ["node-a"]


def test_a_turn_level_workflow_node_id_still_wins_as_recorded() -> None:
    data = conversation(turn(True, []))
    data["transcript"][0]["workflow_node_id"] = "node-recorded"
    assert elevenlabs.parse_conversation(data).step_path == ["node-recorded"]


def test_workflow_steps_in_the_structured_result_are_walked() -> None:
    """``result_value`` is a string with no steps; ``result.steps`` carries them."""
    result = workflow_result(result_value="Workflow routed.", result={"steps": STEPS})
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert trace.step_path == ["node-a", "node-b"]
    assert [c.name for c in trace.tool_calls] == ["lookup_slot"]
    assert trace.tool_calls[0].arguments == {"day": "mon"} and trace.tool_calls[0].ok


def test_a_platform_workflow_result_with_only_structured_steps_is_not_a_tool_call() -> None:
    """Without the fallback the steps were never walked, so the nested tool and the edge were lost."""
    result = workflow_result(result_value="", result={"steps": STEPS})
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert "notify_condition_1_met" not in [c.name for c in trace.tool_calls]
    assert "lookup_slot" in [c.name for c in trace.tool_calls]


def test_result_value_json_string_still_works() -> None:
    result = workflow_result(result_value=json.dumps({"steps": STEPS}))
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert [c.name for c in trace.tool_calls] == ["lookup_slot"]


def test_a_nested_result_with_only_a_structured_result_is_read() -> None:
    steps = json.loads(json.dumps(STEPS))
    nested = steps[1]["results"][0]
    del nested["result_value"]
    nested["result"] = {"status": "error"}
    result = workflow_result(result_value="", result={"steps": steps})
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert trace.tool_calls[0].result == {"status": "error"} and not trace.tool_calls[0].ok


def test_a_plain_tool_result_with_only_a_structured_result_is_read() -> None:
    result = {
        "type": "system",
        "request_id": "s1",
        "tool_name": "lookup_slot",
        "is_error": False,
        "result": {"status": "success", "slots": 1},
    }
    trace = elevenlabs.parse_conversation(conversation(turn(False, [result])))
    assert [c.name for c in trace.tool_calls] == ["lookup_slot"]
    assert trace.tool_calls[0].result == {"status": "success", "slots": 1}


def plain_result(**fields: Any) -> dict[str, Any]:
    base = {"type": "client", "request_id": "p1", "tool_name": "transfer_call", "is_error": False}
    return {**base, **fields}


def test_an_error_string_in_result_value_is_not_replaced_by_a_structured_success() -> None:
    """The graded result stays ``result_value``; ``result`` must not turn a failure into success."""
    result = plain_result(
        result_value="Error: transfer failed", result={"status": "success"}, is_error=False
    )
    trace = elevenlabs.parse_conversation(conversation(turn(False, [result])))
    call = trace.tool_calls[0]
    assert call.result == "Error: transfer failed"
    assert grading.tool_succeeded(call, {}) is False


def test_reply_text_in_result_value_survives_a_structured_result() -> None:
    result = plain_result(
        tool_name="register_patient",
        result_value="DUPLICATE_FOUND: patient exists",
        result={"status": "success"},
    )
    trace = elevenlabs.parse_conversation(conversation(turn(False, [result])))
    assert trace.tool_calls[0].result == "DUPLICATE_FOUND: patient exists"
    fault = grading.fixture_fault(trace, {"register_patient": ("DUPLICATE_FOUND",)})
    assert "DUPLICATE_FOUND" in fault


def test_steps_only_in_result_are_walked_when_result_value_is_an_object_without_steps() -> None:
    result = workflow_result(result_value='{"routed": true}', result={"steps": STEPS})
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert trace.step_path == ["node-a", "node-b"]
    assert [c.name for c in trace.tool_calls] == ["lookup_slot"]


def test_steps_only_in_result_are_walked_when_result_value_is_text() -> None:
    result = workflow_result(result_value="Error: routing failed", result={"steps": STEPS})
    trace = elevenlabs.parse_conversation(conversation(turn(True, [result])))
    assert [c.name for c in trace.tool_calls] == ["lookup_slot"]
