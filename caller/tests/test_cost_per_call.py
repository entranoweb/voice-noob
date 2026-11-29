"""The cost of every call, read from the call's own trace and kept per run.

Fault 8 from a rig after ~1,500 calls: no run file held what the call cost, so a
summary could not say what a batch spent.

Fixtures are hand-made and doc-derived (field names from the providers' reference
pages: ElevenLabs ``metadata.cost_fiat``, Retell ``call_cost.combined_cost`` in cents,
Vapi ``cost`` in USD with ``usageComplete`` on ModelCost). The amounts are neutral
placeholders. No test touches the network.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from test_acceptance import page, run_directory
from test_agent_version import V1, V2, conversation, fixture, tagged, vapi_report
from test_batch_and_report import FAST, FixedTrace, agent, bank, scenario  # noqa: F401
from test_manifest import stored

from synthiq_caller import cli, scorecard
from synthiq_caller.batch import run_batch
from synthiq_caller.report import render, summarise
from synthiq_caller.traces import elevenlabs, retell, vapi
from synthiq_caller.traces.base import Trace
from synthiq_caller.traces.meta import cost_block, make, unknown


def with_cost(base: dict[str, Any], amount: Any, unit: str, final: Any = None) -> dict[str, Any]:
    return {**base, **cost_block(amount, unit, final, "test:cost")}


def costed(meta: dict[str, Any], amount: Any, unit: str = "usd", final: Any = None) -> Any:
    return with_cost(meta, amount, unit, final)


# --- what each provider's record says ---------------------------------------------


def test_elevenlabs_reads_cost_fiat_as_usd_and_never_calls_it_final() -> None:
    data = conversation(agent_id="a")
    data["metadata"]["cost_fiat"] = 0.25
    data["metadata"]["cost"] = 400  # unit undocumented: not used
    meta = elevenlabs.parse_conversation(data).provider_meta
    assert meta is not None
    assert meta["cost_amount"] == 0.25 and meta["cost_unit"] == "usd"
    assert meta["cost_source"] == "elevenlabs:metadata.cost_fiat"
    assert meta["cost_final"] is None  # no provider documents when a cost is final
    assert meta["cost_unknown_reason"] is None


def test_elevenlabs_null_or_missing_cost_fiat_is_unknown_with_a_reason_never_zero() -> None:
    for fiat in (None, "absent"):
        data = conversation(agent_id="a")
        data["metadata"]["cost"] = 400
        if fiat == "absent":
            data["metadata"].pop("cost_fiat", None)
        else:
            data["metadata"]["cost_fiat"] = None
        meta = elevenlabs.parse_conversation(data).provider_meta
        assert meta is not None
        assert meta["cost_amount"] is None and meta["cost_unit"] is None
        assert meta["cost_final"] is None and meta["cost_source"] is None
        assert "cost_fiat" in meta["cost_unknown_reason"]
        assert "unit is not documented" in meta["cost_unknown_reason"]  # metadata.cost left out


def test_retell_cost_is_cents_and_stays_cents() -> None:
    call = fixture("retell_get_call_doc_derived.json")
    call["call_cost"] = {"combined_cost": 70, "product_costs": [], "total_duration_seconds": 60}
    meta = retell.parse_call(call).provider_meta
    assert meta is not None
    assert (meta["cost_amount"], meta["cost_unit"]) == (70, "cents")
    assert meta["cost_source"] == "retell:call_cost.combined_cost"
    assert meta["cost_final"] is None


def test_retell_without_call_cost_is_unknown_with_a_reason() -> None:
    call = fixture("retell_get_call_doc_derived.json")
    call.pop("call_cost", None)
    meta = retell.parse_call(call).provider_meta
    assert meta is not None
    assert meta["cost_amount"] is None and "call_cost" in meta["cost_unknown_reason"]


def test_vapi_cost_is_usd_and_not_final_when_usage_is_incomplete() -> None:
    whole = vapi_report()
    whole["message"]["cost"] = 0.12
    whole["message"]["costs"] = [{"type": "model", "cost": 0.1, "usageComplete": True}]
    meta = vapi.parse_call(whole).provider_meta
    assert meta is not None
    assert (meta["cost_amount"], meta["cost_unit"], meta["cost_source"]) == (
        0.12,
        "usd",
        "vapi:cost",
    )
    assert meta["cost_final"] is None  # complete usage still is not a statement of finality
    partial = vapi_report()
    partial["message"]["cost"] = 0.12
    partial["message"]["costs"] = [
        {"type": "model", "cost": 0.1, "usageComplete": True},
        {"type": "model", "cost": 0.02, "usageComplete": False},
    ]
    meta = vapi.parse_call(partial).provider_meta
    assert meta is not None and meta["cost_amount"] == 0.12 and meta["cost_final"] is False


def test_vapi_incomplete_usage_on_the_calls_own_costs_is_partial_too() -> None:
    """``GET /call/{id}``: ``costs[]`` sits on the call; ``usageComplete`` only on a ModelCost."""
    data = vapi_report(cost=0.5)
    data["message"]["call"]["costs"] = [{"type": "model", "cost": 0.4, "usageComplete": False}]
    meta = vapi.parse_call(data).provider_meta
    assert meta is not None and meta["cost_amount"] == 0.5 and meta["cost_final"] is False


def test_vapi_without_cost_is_unknown_with_a_reason() -> None:
    meta = vapi.parse_call(vapi_report()).provider_meta
    assert meta is not None
    assert meta["cost_amount"] is None and "no cost" in meta["cost_unknown_reason"]


def test_a_missing_or_malformed_amount_is_never_zero_or_empty() -> None:
    for bad in (None, "", "0.5", True, float("nan"), -1):
        block = cost_block(bad, "usd", None, "x")
        assert block["cost_amount"] is None, bad
        assert block["cost_unit"] is None and block["cost_source"] is None
        assert block["cost_unknown_reason"]
    assert cost_block(0, "usd", None, "x")["cost_amount"] == 0  # a stated zero is a cost


def test_a_block_with_no_cost_given_says_why_and_unknown_blocks_carry_the_keys() -> None:
    for meta in (make("retell"), unknown("no trace")):
        assert meta["cost_amount"] is None and meta["cost_unknown_reason"]


# --- the run record -----------------------------------------------------------------


class CostedTrace(FixedTrace):
    async def read(self, call_ref: str) -> Trace:
        trace = await super().read(call_ref)
        trace.provider_meta = with_cost(
            make("retell", agent_id="a", version=1, source="x"), 12, "cents"
        )
        return trace


async def test_a_run_records_the_cost_its_own_trace_states(
    bank: Any,  # noqa: F811
    tmp_path: Path,
) -> None:
    def make_leg() -> Any:
        leg, _ = agent()
        return leg, CostedTrace("20th of February, 2002")

    await run_batch(
        [("a.json", scenario("a"))], make_leg, bank, tmp_path / "runs", turn_settings=FAST
    )
    meta = stored(tmp_path / "runs", "run-001.json")["record"]["provider_meta"]
    assert (meta["cost_amount"], meta["cost_unit"]) == (12, "cents")


def test_the_operators_label_never_becomes_a_cost(tmp_path: Path) -> None:
    from test_manifest import rehearse

    out = rehearse(tmp_path, "--target-version", "build 7 cost 5")
    meta = stored(out, "run-001.json")["record"]["provider_meta"]
    assert meta["cost_amount"] is None and "fake leg" in meta["cost_unknown_reason"]


# --- summaries ----------------------------------------------------------------------

U1 = costed(V1, 0.25)
U1B = costed(V1, 0.5)
C2 = costed(V2, 70, "cents")
# A version block as R5 stored it: no cost keys at all.
OLD_V1 = {k: v for k, v in V1.items() if not k.startswith("cost_")}


def test_the_report_sums_known_costs_per_unit_and_says_n_of_n_costed(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 4, extra=tagged([U1, U1B, OLD_V1, C2]))
    text = render(summarise(out))
    assert "USD 0.75 from 2 of 3 costed" in text
    assert "70 cents from 1 of 1 costed" in text
    assert "1 not costed" in text
    assert "not recorded for this run" in text  # the reason for the uncosted call


def test_a_missing_cost_is_not_counted_as_zero(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 2, extra=tagged([V1, V1]))
    text = render(summarise(out))
    assert "no cost known for any of 2 call(s)" in text
    assert "USD 0" not in text


def test_units_are_never_mixed_in_one_group(tmp_path: Path) -> None:
    same = {**V1}
    out = run_directory(
        tmp_path, ["passed"] * 2, extra=tagged([costed(same, 1, "usd"), costed(same, 100, "cents")])
    )
    text = render(summarise(out))
    assert "USD 1 from 1 of 2 costed" in text and "100 cents from 1 of 2 costed" in text
    assert "101" not in text


def test_a_partial_or_unconfirmed_cost_is_never_presented_as_exact(tmp_path: Path) -> None:
    out = run_directory(
        tmp_path,
        ["passed"] * 3,
        extra=tagged(
            [costed(V1, 1, "usd", False), costed(V1, 2, "usd", None), costed(V1, 4, "usd", True)]
        ),
    )
    text = render(summarise(out))
    assert "1 partial (understated)" in text
    assert "finality not stated for 1" in text
    assert "exact" not in text.replace("not exact", "")  # never claimed as exact


def test_cost_is_grouped_by_version(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 3, extra=tagged([U1, U1B, costed(V2, 3)]))
    card = scorecard.build([out])
    by = {v["agent_version"]: v["cost"] for v in card["versions"]}
    assert by["ver-1"]["totals"] == [
        {
            "unit": "usd",
            "amount": 0.75,
            "costed": 2,
            "partial": 0,
            "final_stated": 0,
            "final_not_stated": 2,
        }
    ]
    assert by["ver-2"]["totals"] == [
        {
            "unit": "usd",
            "amount": 3.0,
            "costed": 1,
            "partial": 0,
            "final_stated": 0,
            "final_not_stated": 1,
        }
    ]
    assert by["ver-1"]["calls"] == 2 and by["ver-1"]["costed"] == 2


def test_old_run_files_load_and_show_unknown_cost_with_a_reason(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 2)  # no provider_meta at all
    card = scorecard.build([out])
    cost = card["versions"][0]["cost"]
    assert cost["costed"] == 0 and cost["calls"] == 2
    assert "before cost was read" in cost["unknown_reasons"][0]["reason"]
    assert cost["totals"] == []


def test_the_scorecard_page_shows_cost_with_the_count(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 2, extra=tagged([U1, V1]))
    html = scorecard.render_html(scorecard.build([out]))
    assert "<th" in html and "Cost" in html
    assert "USD 0.25 from 1 of 2 costed" in html


def test_the_acceptance_page_shows_cost(tmp_path: Path) -> None:
    out = run_directory(tmp_path, ["passed"] * 59, extra=tagged([U1] * 59))
    code, text = page(out)
    assert code == 0
    assert "USD 14.75 from 59 of 59 costed" in text
    assert "finality not stated for 59" in text


def test_compare_shows_both_sides_cost(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base_dir = run_directory(tmp_path, ["passed"] * 2, name="b", extra=tagged([U1, U1]))
    base = tmp_path / "base.json"
    assert cli.main(["baseline", str(base_dir), "--out", str(base)]) == 0
    now = run_directory(tmp_path, ["passed"] * 2, name="n", extra=tagged([V1, V1]))
    cli.main(["compare", str(now), "--baseline", str(base)])
    out = capsys.readouterr().out
    assert "USD 0.5 from 2 of 2 costed" in out
    assert "no cost known for any of 2 call(s)" in out
    old = json.loads(base.read_text(encoding="utf-8"))
    for group in old["agent_versions"]:
        group.pop("cost", None)  # a baseline made before cost was kept
    base.write_text(json.dumps(old), encoding="utf-8")
    cli.main(["compare", str(now), "--baseline", str(base)])
    assert (
        "baseline cost: not recorded (baseline made before cost was kept)"
        in capsys.readouterr().out
    )
