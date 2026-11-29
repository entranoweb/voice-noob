"""The agent version of every call, read from the call's own trace and kept per run.

Fault 4 from a rig after ~1,500 calls: the version was one label typed per batch,
so when the agent changed mid-batch two versions were pooled into one pass rate.

Fixtures: the ElevenLabs conversations are recorded shapes (``elevenlabs_2ttj.json``)
EXTENDED BY HAND here with ``version_id`` / ``branch_id`` / ``agent_metadata``, because
no recording carries them. The Retell and Vapi payloads are the DOC-DERIVED fixtures,
extended the same way. Nothing here is a capture of a real account, and no test touches
the network.
"""

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from test_acceptance import page, run_directory
from test_batch_and_report import FAST, FixedTrace, agent, bank, scenario  # noqa: F401
from test_manifest import rehearse, stored
from test_post_merge_review import record

from synthiq_caller import cli
from synthiq_caller.batch import reread_missing_traces, run_batch
from synthiq_caller.jsonio import write_json
from synthiq_caller.report import render, summarise
from synthiq_caller.traces import elevenlabs, retell, vapi
from synthiq_caller.traces.base import Trace
from synthiq_caller.traces.meta import make, unknown

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return data


def conversation(**top: Any) -> dict[str, Any]:
    """A recorded ElevenLabs conversation, with version fields added by hand."""
    data = fixture("elevenlabs_2ttj.json")
    data.update(top)
    return data


# --- what each provider's record says ---------------------------------------------


def test_elevenlabs_reads_version_branch_and_agent_from_the_conversation() -> None:
    meta = elevenlabs.parse_conversation(
        conversation(agent_id="agent-a", version_id="ver-3", branch_id="branch-main")
    ).provider_meta
    assert meta == {
        "provider": "elevenlabs",
        "agent_id": "agent-a",
        "agent_version": "ver-3",
        "branch_id": "branch-main",
        "version_source": "elevenlabs:version_id",
        "version_unknown_reason": None,
        # No cost in the recorded shape: unknown, with the reason (see test_cost_per_call.py).
        "cost_amount": None,
        "cost_unit": None,
        "cost_final": None,
        "cost_source": None,
        "cost_unknown_reason": meta["cost_unknown_reason"],
    }


def test_elevenlabs_with_no_version_is_unknown_with_a_reason_not_empty() -> None:
    meta = elevenlabs.parse_conversation(conversation(agent_id="agent-a")).provider_meta
    assert meta is not None
    assert meta["agent_version"] is None and meta["version_source"] is None
    assert "no version_id" in meta["version_unknown_reason"]


def test_elevenlabs_takes_the_version_from_the_turns_when_the_top_level_has_none() -> None:
    data = conversation()
    for turn in data["transcript"]:
        if turn["role"] == "agent":
            turn["agent_metadata"] = {"agent_id": "agent-a", "version_id": "ver-3"}
    meta = elevenlabs.parse_conversation(data).provider_meta
    assert meta is not None
    assert meta["agent_version"] == "ver-3" and meta["agent_id"] == "agent-a"
    assert meta["version_source"] == "elevenlabs:transcript.agent_metadata.version_id"


def test_elevenlabs_turns_that_disagree_with_the_top_level_are_recorded_not_resolved() -> None:
    data = conversation(version_id="ver-3")
    agent_turns = [t for t in data["transcript"] if t["role"] == "agent"]
    agent_turns[0]["agent_metadata"] = {"version_id": "ver-3"}
    agent_turns[1]["agent_metadata"] = {"version_id": "ver-4"}
    meta = elevenlabs.parse_conversation(data).provider_meta
    assert meta is not None
    assert meta["agent_version"] is None  # neither one is picked
    assert meta["versions_seen"] == ["ver-3", "ver-4"]
    assert "more than one version" in meta["version_unknown_reason"]


def test_retell_reads_agent_version_and_agent_id() -> None:
    meta = retell.parse_call(fixture("retell_get_call_doc_derived.json")).provider_meta
    assert meta is not None
    assert (meta["provider"], meta["agent_version"], meta["version_source"]) == (
        "retell",
        "1",
        "retell:agent_version",
    )
    assert meta["agent_id"] == "oBeDLoLOeuAbiuaMFXRtDOLriTJ5tSxD"


def test_retell_version_zero_is_a_version_and_a_missing_one_is_not() -> None:
    call = fixture("retell_get_call_doc_derived.json")
    call["agent_version"] = 0
    meta = retell.parse_call(call).provider_meta
    assert meta is not None and meta["agent_version"] == "0"
    del call["agent_version"]
    meta = retell.parse_call(call).provider_meta
    assert meta is not None and meta["agent_version"] is None
    assert "no agent_version" in meta["version_unknown_reason"]


def vapi_report(message: dict[str, Any] | None = None, **call: Any) -> dict[str, Any]:
    """The documented end-of-call-report shape (docs.vapi.ai/server-url/end-of-call-report).

    ``assistantVersion`` is a field of the report ``message`` itself (the SDK's
    ServerMessageEndOfCallReport); ``assistantId`` / ``squadId`` exist only on the embedded
    ``message.call`` (a Call), which the docs warn "can be incomplete". Pass ``message=`` for
    the former and keyword arguments for the latter.
    """
    data = fixture("vapi_end_of_call_report_doc_derived.json")
    data["message"]["call"].update(call)
    data["message"].update(message or {})
    return data


def test_vapi_reads_assistant_id_and_version() -> None:
    meta = vapi.parse_call(
        vapi_report({"assistantVersion": "7"}, assistantId="asst-1")
    ).provider_meta
    assert meta is not None
    assert (meta["agent_id"], meta["agent_version"], meta["version_source"]) == (
        "asst-1",
        "7",
        "vapi:assistantVersion",
    )


def test_vapi_null_version_follows_latest_and_is_not_recorded_as_a_version() -> None:
    meta = vapi.parse_call(
        vapi_report({"assistantVersion": None}, assistantId="asst-1")
    ).provider_meta
    assert meta is not None
    assert meta["agent_id"] == "asst-1" and meta["agent_version"] is None
    assert "follows the latest" in meta["version_unknown_reason"]


def test_vapi_webhook_version_at_message_level_is_read_without_any_id() -> None:
    """The documented webhook: message.assistantVersion, and message.call is only id/type/status."""
    data = vapi_report({"assistantVersion": "4"})
    assert data["message"]["call"] == {"id": "call_doc_example_1"}
    meta = vapi.parse_call(data).provider_meta
    assert meta is not None
    assert meta["agent_version"] == "4" and meta["version_source"] == "vapi:assistantVersion"
    assert meta["agent_id"] is None  # the webhook does not name it here; never invented
    assert meta["version_unknown_reason"] is None


def test_vapi_webhook_version_at_message_level_takes_the_id_from_the_call() -> None:
    meta = vapi.parse_call(
        vapi_report({"assistantVersion": "4"}, assistantId="asst-1")
    ).provider_meta
    assert meta is not None
    assert (meta["agent_id"], meta["agent_version"]) == ("asst-1", "4")


def test_vapi_webhook_with_no_id_and_no_version_stays_unknown_with_a_reason() -> None:
    for message in ({}, {"assistantVersion": None}):
        meta = vapi.parse_call(vapi_report(message)).provider_meta
        assert meta is not None and meta["agent_version"] is None
        assert "names no assistantId or squadId" in meta["version_unknown_reason"]


def test_vapi_squad_is_read_as_a_squad() -> None:
    meta = vapi.parse_call(vapi_report(squadId="squad-1", squadVersion=2)).provider_meta
    assert meta is not None
    assert (meta["agent_id"], meta["agent_version"], meta["version_source"]) == (
        "squad-1",
        "2",
        "vapi:squadVersion",
    )


def test_a_stored_trace_keeps_its_block_and_an_old_one_has_none() -> None:
    meta = make("retell", agent_id="a", version=3, source="retell:agent_version")
    again = Trace.from_json(Trace(call_ref="c", provider_meta=meta).to_json())
    assert again.provider_meta == meta
    assert Trace.from_json({"call_ref": "c"}).provider_meta is None


# --- the run record -----------------------------------------------------------------


class VersionedTrace(FixedTrace):
    def __init__(self, stored_value: str, version: str | None) -> None:
        super().__init__(stored_value)
        self.version = version

    async def read(self, call_ref: str) -> Trace:
        trace = await super().read(call_ref)
        trace.provider_meta = (
            make("elevenlabs", agent_id="agent-a", version=self.version, source="x:v")
            if self.version
            else unknown("the conversation has no version_id")
        )
        return trace


async def test_a_run_records_the_version_its_trace_states(bank: Any, tmp_path: Path) -> None:  # noqa: F811
    def make_leg() -> Any:
        leg, _ = agent()
        return leg, VersionedTrace("20th of February, 2002", "ver-9")

    await run_batch(
        [("a.json", scenario("a"))], make_leg, bank, tmp_path / "runs", turn_settings=FAST
    )
    run = stored(tmp_path / "runs", "run-001.json")
    assert run["record"]["call_ref"]
    assert run["record"]["provider_meta"]["agent_version"] == "ver-9"
    assert run["record"]["provider_meta"]["agent_id"] == "agent-a"


async def test_a_trace_without_a_provider_record_is_unknown_whatever_the_label_says(
    bank: Any,  # noqa: F811
    tmp_path: Path,
) -> None:
    # FixedTrace reads no provider record. The operator's label (in the manifest, from
    # --target-version) must not be what fills the version in.
    await run_batch([("a.json", scenario("a"))], agent, bank, tmp_path / "runs", turn_settings=FAST)
    meta = stored(tmp_path / "runs", "run-001.json")["record"]["provider_meta"]
    assert meta["agent_version"] is None and meta["version_source"] is None
    assert meta["version_unknown_reason"]


def test_the_fake_leg_is_unknown_with_that_reason_and_the_label_is_kept_apart(
    tmp_path: Path,
) -> None:
    out = rehearse(tmp_path, "--target-version", "build 7")
    run = stored(out, "run-001.json")
    meta = run["record"]["provider_meta"]
    assert meta["agent_version"] is None
    assert "fake leg" in meta["version_unknown_reason"]
    target = stored(out, "manifest.json")["entries"][0]["target"]
    assert target["version_label"] == "build 7" and "version" not in target


async def test_a_call_with_no_trace_says_why_there_is_no_version(
    bank: Any,  # noqa: F811
    tmp_path: Path,
) -> None:
    def no_trace() -> Any:
        leg, _ = agent()
        return leg, None

    await run_batch(
        [("a.json", scenario("a"))], no_trace, bank, tmp_path / "runs", turn_settings=FAST
    )
    meta = stored(tmp_path / "runs", "run-001.json")["record"]["provider_meta"]
    assert meta["agent_version"] is None
    assert "no provider trace" in meta["version_unknown_reason"]


async def test_reread_states_the_version_from_the_new_trace(tmp_path: Path) -> None:
    out = tmp_path / "runs"
    out.mkdir()
    write_json(
        out / "run-001.json",
        {
            "record": record().to_json(),
            "trace": None,
            "trace_error": "gone",
            "grade": {"scenario": "s", "outcome": "ungraded", "checks": [], "fields": []},
        },
    )

    class Reader:
        async def read(self, call_ref: str) -> Trace:
            return Trace(
                call_ref=call_ref,
                tool_calls=[],
                step_path=["S1"],
                provider_meta=make(
                    "retell", agent_id="a", version=4, source="retell:agent_version"
                ),
            )

    assert await reread_missing_traces(out, Reader()) == 1  # type: ignore[arg-type]
    assert stored(out, "run-001.json")["record"]["provider_meta"]["agent_version"] == "4"


# --- results split by version --------------------------------------------------------

V1 = make("elevenlabs", agent_id="agent-a", version="ver-1", source="elevenlabs:version_id")
V2 = make("elevenlabs", agent_id="agent-a", version="ver-2", source="elevenlabs:version_id")
NONE = unknown("the conversation has no version_id", "elevenlabs")


def tagged(versions: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    return {
        n: {"record": {**record().to_json(), "provider_meta": m}} for n, m in enumerate(versions)
    }


def two_versions(root: Path, passed_v1: int = 59, passed_v2: int = 59, failed_v2: int = 0) -> Path:
    outcomes = ["passed"] * passed_v1 + ["passed"] * passed_v2 + ["failed"] * failed_v2
    metas = [V1] * passed_v1 + [V2] * (passed_v2 + failed_v2)
    return run_directory(root, outcomes, extra=tagged(metas))


def test_the_report_splits_calls_by_version_and_flags_a_mix(tmp_path: Path) -> None:
    out = two_versions(tmp_path, 3, 2)
    text = render(summarise(out))
    assert "elevenlabs/agent-a version ver-1: 3 call(s), 3 reached, 3 passed of 3 graded" in text
    assert "elevenlabs/agent-a version ver-2: 2 call(s), 2 reached, 2 passed of 2 graded" in text
    assert "WARNING: these calls reached 2 different agent version groups" in text


def test_a_call_with_no_observed_version_is_its_own_group(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 3, extra=tagged([V1, V1, NONE]))
    text = render(summarise(out))
    assert "version UNKNOWN (the conversation has no version_id): 1 call(s)" in text
    assert "ver-1: 2 call(s)" in text


def test_a_directory_stored_before_versions_were_kept_is_one_unknown_group(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 3)
    text = render(summarise(out))
    assert "version UNKNOWN (not recorded for this run" in text
    assert "WARNING" not in text


def test_the_scorecard_lists_each_version_and_says_when_they_are_mixed(tmp_path: Path) -> None:
    from synthiq_caller import scorecard

    card = scorecard.build([two_versions(tmp_path, 3, 2)])
    assert [(v["agent_version"], v["calls"]) for v in card["versions"]] == [
        ("ver-1", 3),
        ("ver-2", 2),
    ]
    assert card["versions_mixed"] is True and card["versions_mixed_graded"] is True


def gate(out: Path, *options: str) -> int:
    return cli.main(["gate", str(out), *options])


def test_gate_refuses_to_pool_two_versions_and_names_them(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = two_versions(tmp_path)  # pooled this would be 118 of 118: met
    assert gate(out) == 2
    err = capsys.readouterr().err
    assert err.startswith("ERROR:") and "ver-1" in err and "ver-2" in err
    assert "--allow-mixed-versions" in err


def test_gate_with_the_flag_judges_each_version_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = two_versions(tmp_path, 59, 58, 1)
    assert gate(out, "--allow-mixed-versions") == 1  # ver-2 alone: 58 of 59 scenarios
    text = capsys.readouterr().out
    assert "== agent version elevenlabs/agent-a version ver-1" in text
    assert "== agent version elevenlabs/agent-a version ver-2" in text
    good = tmp_path / "again"
    good.mkdir()
    assert gate(two_versions(good), "--allow-mixed-versions") == 0


def test_gate_still_judges_a_single_version_and_an_old_directory(tmp_path: Path) -> None:
    assert gate(run_directory(tmp_path, ["passed"] * 59, extra=tagged([V1] * 59))) == 0
    assert gate(run_directory(tmp_path, ["passed"] * 59, name="old")) == 0


def test_a_known_version_beside_an_unknown_one_is_not_pooled_either(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run_directory(tmp_path, ["passed"] * 60, extra=tagged([V1] * 30 + [NONE] * 30))
    assert gate(out) == 2
    assert "UNKNOWN" in capsys.readouterr().err


def test_acceptance_refuses_to_pool_two_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, text = page(two_versions(tmp_path))
    assert code == 2 and text == ""
    err = capsys.readouterr().err
    assert err.startswith("ERROR:") and "ver-1" in err and "ver-2" in err


def test_acceptance_with_the_flag_gives_a_verdict_per_version(tmp_path: Path) -> None:
    code, text = page(two_versions(tmp_path, 59, 58, 1), "--allow-mixed-versions")
    assert code == 1
    found = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    by_version = {v["agent_version"]: v["met"] for v in found["per_version_verdicts"]}
    assert by_version == {"ver-1": True, "ver-2": False}
    assert "These calls reached more than one agent version" in text
    assert "The claim is met" not in text


def test_the_operator_label_is_kept_apart_and_a_disagreement_is_said(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 59, version="build 7", extra=tagged([V1] * 59))
    code, text = page(out)
    assert code == 0
    assert "version label" in text and "typed by the operator" in text
    assert "DISAGREES with the observed version(s)" in text
    found = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    assert found["operator_version_labels"] == ["build 7"]
    assert [v["agent_version"] for v in found["agent_versions"]] == ["ver-1"]


def test_a_label_with_no_observed_version_is_not_taken_as_one(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 3, version="build 7")
    text = render(summarise(out), ["build 7"])
    assert "No call states a version, so nothing here confirms or contradicts the label" in text
    assert "DISAGREES" not in text


def test_compare_shows_the_version_on_each_side(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    before = run_directory(tmp_path, ["passed"] * 4, name="before", extra=tagged([V1] * 4))
    after = run_directory(tmp_path, ["passed"] * 4, name="after", extra=tagged([V2] * 4))
    base = tmp_path / "base.json"
    assert cli.main(["baseline", str(before), "--out", str(base)]) == 0
    capsys.readouterr()
    assert cli.main(["compare", str(after), "--baseline", str(base)]) == 0
    text = capsys.readouterr().out
    assert "baseline: elevenlabs/agent-a version ver-1" in text
    assert "now:      elevenlabs/agent-a version ver-2" in text
    assert "The two sides reached different agent versions" in text


def test_compare_fail_on_refuses_a_batch_that_spans_versions(tmp_path: Path) -> None:
    before = run_directory(tmp_path, ["passed"] * 4, name="before", extra=tagged([V1] * 4))
    mixed = run_directory(tmp_path, ["passed"] * 4, name="after", extra=tagged([V1, V1, V2, V2]))
    base = tmp_path / "base.json"
    assert cli.main(["baseline", str(before), "--out", str(base)]) == 0
    assert cli.main(["compare", str(mixed), "--baseline", str(base), "--fail-on", "any"]) == 1


def test_forget_does_not_redact_the_version_ids(tmp_path: Path) -> None:
    from synthiq_caller.forget import _scrub

    block = copy.deepcopy(V1)
    block["version_unknown_reason"] = None
    scrubbed = _scrub({"record": {"provider_meta": block}}, "[redacted x]", "", set())
    assert scrubbed["record"]["provider_meta"]["agent_version"] == "ver-1"
    assert scrubbed["record"]["provider_meta"]["agent_id"] == "agent-a"


def test_the_scorecard_page_shows_each_version_and_the_warning(tmp_path: Path) -> None:
    from synthiq_caller import scorecard

    html = scorecard.render_html(scorecard.build([two_versions(tmp_path, 3, 2)]))
    assert "<h2>Agent version</h2>" in html
    assert "ver-1" in html and "ver-2" in html
    assert "more than one agent version group" in html


# --- review findings on the first version of this change ---------------------------------


def make_baseline(root: Path, name: str, metas: list[dict[str, Any]]) -> Path:
    out = run_directory(root, ["passed"] * len(metas), name=name, extra=tagged(metas))
    base = root / f"{name}-base.json"
    assert cli.main(["baseline", str(out), "--out", str(base)]) == 0
    return base


def compare(root: Path, current: Path, base: Path, *options: str) -> int:
    return cli.main(
        ["compare", str(current), "--baseline", str(base), "--fail-on", "any", *options]
    )


def test_compare_fail_on_refuses_a_baseline_made_from_two_versions(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = make_baseline(tmp_path, "mixedbase", [V1, V1, V2, V2])
    now = run_directory(tmp_path, ["passed"] * 4, name="now", extra=tagged([V2] * 4))
    assert compare(tmp_path, now, base) == 1
    assert "baseline was made from 2 agent version groups" in capsys.readouterr().out
    assert compare(tmp_path, now, base, "--allow-mixed-versions") == 0


def test_compare_fail_on_refuses_a_known_batch_against_a_baseline_with_no_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = make_baseline(tmp_path, "oldbase", [NONE] * 4)
    stored_base = json.loads(base.read_text(encoding="utf-8"))
    stored_base.pop("agent_versions", None)  # a baseline made before versions were read
    base.write_text(json.dumps(stored_base), encoding="utf-8")
    now = run_directory(tmp_path, ["passed"] * 4, name="now", extra=tagged([V2] * 4))
    assert compare(tmp_path, now, base) == 1
    assert "the baseline has none observed" in capsys.readouterr().out
    assert compare(tmp_path, now, base, "--allow-mixed-versions") == 0


def test_compare_of_unknown_against_unknown_still_passes_like_the_fake_rehearsal(
    tmp_path: Path,
) -> None:
    base = make_baseline(tmp_path, "fakebase", [NONE] * 4)
    now = run_directory(tmp_path, ["passed"] * 4, name="now", extra=tagged([NONE] * 4))
    assert compare(tmp_path, now, base) == 0
    # and against a baseline stored before versions existed, as the committed one is
    stored_base = json.loads(base.read_text(encoding="utf-8"))
    stored_base.pop("agent_versions", None)
    base.write_text(json.dumps(stored_base), encoding="utf-8")
    assert compare(tmp_path, now, base) == 0


def test_an_all_unknown_batch_passes_the_gate_with_a_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run_directory(tmp_path, ["passed"] * 59, extra=tagged([NONE] * 59))
    assert gate(out) == 0
    text = capsys.readouterr().out
    assert (
        "NOTE: agent version not observed for any call: results cannot be tied to a version" in text
    )


def test_a_batch_with_a_known_version_has_no_not_observed_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run_directory(tmp_path, ["passed"] * 59, extra=tagged([V1] * 59))
    assert gate(out) == 0
    assert "agent version not observed" not in capsys.readouterr().out


def test_an_all_unknown_acceptance_says_so_on_the_page_and_in_the_terminal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run_directory(tmp_path, ["passed"] * 59, extra=tagged([NONE] * 59))
    code, text = page(out)
    assert code == 0
    assert "agent version not observed for any call: results cannot be tied to a version" in text
    assert "NOTE: agent version not observed for any call" in capsys.readouterr().out


def test_integral_floats_are_the_same_version_as_the_integer_and_a_padded_string_is_not() -> None:
    def version(value: Any) -> Any:
        return retell.parse_call(
            {**fixture("retell_get_call_doc_derived.json"), "agent_version": value}
        ).provider_meta[  # type: ignore[index]
            "agent_version"
        ]

    assert version(3.0) == version(3) == version("3") == "3"
    assert version(2.5) == "2.5"
    assert version("03") == "03"  # an opaque id: never read as a number
    assert version(0.0) == "0"


def test_vapi_uses_the_squad_version_when_the_assistant_version_is_null() -> None:
    meta = vapi.parse_call(
        vapi_report(
            {"assistantVersion": None}, assistantId="asst-1", squadId="squad-1", squadVersion=5
        )
    ).provider_meta
    assert meta is not None
    assert (meta["agent_id"], meta["agent_version"], meta["version_source"]) == (
        "squad-1",
        "5",
        "vapi:squadVersion",
    )


def test_vapi_keeps_the_assistant_version_when_both_have_one() -> None:
    meta = vapi.parse_call(
        vapi_report(
            {"assistantVersion": "2"}, assistantId="asst-1", squadId="squad-1", squadVersion=5
        )
    ).provider_meta
    assert meta is not None and meta["agent_id"] == "asst-1" and meta["agent_version"] == "2"


def test_an_unknown_group_lists_every_cause_with_its_count(tmp_path: Path) -> None:
    fake = unknown("fake leg: a scripted stand-in for an agent, so there is no provider record")
    lost = unknown(
        "no trace was read for this call (it did not connect, or gave no call reference)"
    )
    out = run_directory(tmp_path, ["passed"] * 5, extra=tagged([fake, fake, fake, lost, lost]))
    summary = summarise(out)
    assert len(summary.versions) == 1  # one unknown group, as before
    text = render(summary)
    assert (
        "fake leg: a scripted stand-in for an agent, so there is no provider record [3 call(s)]"
        in text
    )
    assert "no trace was read for this call" in text and "[2 call(s)]" in text
    (tally,) = summary.versions.values()
    assert [(r["calls"]) for r in tally.to_json()["unknown_reasons"]] == [3, 2]


# --- not-reached calls (#91) ------------------------------------------------------------


def test_a_version_group_carries_reached_graded_and_passed_counts(tmp_path: Path) -> None:
    out = run_directory(
        tmp_path,
        ["passed", "failed", "not_reached", "not_reached", "passed"],
        extra=tagged([V1, V1, V1, V1, V2]),
    )
    summary = summarise(out)
    by_version = {t.meta["agent_version"]: t.to_json() for t in summary.versions.values()}
    one = by_version["ver-1"]
    assert (one["calls"], one["reached"], one["not_reached"]) == (4, 2, 2)
    assert (one["graded"], one["passed"], one["failed"]) == (2, 1, 1)
    two = by_version["ver-2"]
    assert (two["calls"], two["reached"], two["not_reached"], two["graded"]) == (1, 1, 0, 1)
    text = render(summary)
    assert "4 call(s), 2 reached, 1 passed of 2 graded, 2 not reached" in text


def test_not_reached_calls_in_another_group_never_make_a_batch_mixed(
    tmp_path: Path,
) -> None:
    # Every graded call is ver-1; the two calls that never connected carry no version.
    out = run_directory(
        tmp_path,
        ["passed"] * 59 + ["not_reached"] * 2,
        extra=tagged([V1] * 59 + [NONE] * 2),
    )
    assert gate(out) == 0
    code, _ = page(out, "--min-reached", "0.9")
    assert code == 0


def test_a_group_with_only_not_reached_calls_is_not_a_second_version(tmp_path: Path) -> None:
    out = run_directory(
        tmp_path,
        ["passed"] * 59 + ["not_reached"] * 3,
        name="r2",
        extra=tagged([V1] * 59 + [V2] * 3),
    )
    assert gate(out) == 0
    from synthiq_caller import scorecard

    card = scorecard.build([out])
    assert card["versions_mixed_graded"] is False
    assert {v["agent_version"]: v["not_reached"] for v in card["versions"]} == {
        "ver-1": 0,
        "ver-2": 3,
    }


def test_the_scorecard_and_acceptance_pages_show_reached_counts(tmp_path: Path) -> None:
    from synthiq_caller import scorecard

    out = run_directory(tmp_path, ["passed"] * 59 + ["not_reached"], extra=tagged([V1] * 59 + [V1]))
    html = scorecard.render_html(scorecard.build([out]))
    assert "Not reached" in html
    _, text = page(out)
    assert "59 reached, 1 not reached" in text


def test_an_unscripted_call_of_one_version_beside_passes_of_another_is_mixed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # #91 counts an unscripted call as unjudged, not graded, but it bears on the verdict (it
    # is part of the unjudged share the gate refuses on), so its version counts.
    out = run_directory(tmp_path, ["unscripted"] + ["passed"] * 59, extra=tagged([V1] + [V2] * 59))
    assert gate(out) == 2
    err = capsys.readouterr().err
    assert err.startswith("ERROR:") and "ver-1" in err and "ver-2" in err
    assert "1 unscripted" in err
    assert gate(out, "--allow-mixed-versions") == 1  # ver-1 alone has nothing graded
    from synthiq_caller import scorecard

    card = scorecard.build([out])
    assert card["versions_mixed_graded"] is True
    assert {v["agent_version"]: v["unscripted"] for v in card["versions"]} == {
        "ver-1": 1,
        "ver-2": 0,
    }


def test_unscripted_calls_of_the_same_version_are_not_a_second_group(tmp_path: Path) -> None:
    out = run_directory(
        tmp_path, ["unscripted"] + ["passed"] * 59, name="same", extra=tagged([V1] * 60)
    )
    # One version, so judged (exit 1: the unscripted call counts against the rate), not refused.
    assert gate(out) == 1
