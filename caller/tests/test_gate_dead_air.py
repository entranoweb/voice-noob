"""A gate is not met by a batch that was mostly dead air, and a rig that could not place a call
is "could not run", never a call quietly left out of the rate."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from test_not_reached_and_unscripted import batch_of, stored
from test_post_merge_review import FAST, bank, record, scenario  # noqa: F401, F811

from synthiq_caller import acceptance, cli
from synthiq_caller.clips import ClipBank
from synthiq_caller.director import Director
from synthiq_caller.grading import RIG_CONNECT_FAILED, grade
from synthiq_caller.legs.twilio_media import CallNotConnected, NumberNotAllowed
from synthiq_caller.report import Summary, fail_under_exit, summarise


def dead_air(passed: int, dead: int) -> list[tuple[str, str]]:
    return [("a", "passed")] * passed + [("a", "not_reached")] * dead


def rig_failed_batch(root: Path, name: str = "r") -> Path:
    """Nine calls that passed and one the rig could not place (a number it may not dial)."""
    out = batch_of(root, [("a", "passed")] * 9, name=name)
    stored(out, 10, "a", "void", cause=RIG_CONNECT_FAILED)
    return out


def test_one_pass_and_nine_dead_air_does_not_meet_the_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = batch_of(tmp_path, dead_air(1, 9))
    assert cli.main(["gate", str(out), "--rate", "0.5", "--confidence", "0.5"]) == 1
    text = capsys.readouterr().out
    assert "only 1 of 10 calls were reached" in text


def test_all_reached_and_passing_meets_the_gate(tmp_path: Path) -> None:
    out = batch_of(tmp_path, dead_air(10, 0))
    assert cli.main(["gate", str(out), "--rate", "0.5", "--confidence", "0.5"]) == 0


def test_the_gate_default_allows_the_share_the_warning_allows(tmp_path: Path) -> None:
    # 8 of 10 reached is the default floor (80%); 7 of 10 is under it.
    eight = batch_of(tmp_path, dead_air(8, 2), name="e")
    seven = batch_of(tmp_path, dead_air(7, 3), name="s")
    args = ["--rate", "0.5", "--confidence", "0.5"]
    assert cli.main(["gate", str(eight), *args]) == 0
    assert cli.main(["gate", str(seven), *args]) == 1
    assert cli.main(["gate", str(seven), *args, "--min-reached", "0.7"]) == 0


def test_acceptance_defaults_to_every_call_reached(tmp_path: Path) -> None:
    nine = batch_of(tmp_path, dead_air(9, 1), name="n")
    found = acceptance.build([nine], generated="2026-11-29 09:00 UTC", allow_no_manifest=True)
    assert found["verdict"] == acceptance.NOT_MET
    assert "only 9 of 10 calls were reached" in found["verdict_reason"]
    out = tmp_path / "page.html"
    assert (
        cli.main(
            [
                "acceptance",
                str(nine),
                "--out",
                str(out),
                "--claim",
                "0.5",
                "--confidence",
                "0.5",
                "--allow-no-manifest",
            ]
        )
        == 1
    )
    allowed = ["--min-reached", "0.9"]
    assert (
        cli.main(
            [
                "acceptance",
                str(nine),
                "--out",
                str(out),
                "--claim",
                "0.5",
                "--confidence",
                "0.5",
                "--allow-no-manifest",
                *allowed,
            ]
        )
        == 0
    )


def test_acceptance_meets_when_every_call_was_reached(tmp_path: Path) -> None:
    ten = batch_of(tmp_path, dead_air(10, 0), name="t")
    found = acceptance.build(
        [ten], claim=0.5, confidence=0.5, generated="2026-11-29 09:00 UTC", allow_no_manifest=True
    )
    assert found["verdict"] == acceptance.MET
    assert found["counts"]["rig_failed"] == 0


def test_fail_under_refuses_too_few_reached_calls() -> None:
    code, text = fail_under_exit(Summary(runs=10, passed=1, not_reached=9), 10)
    assert code == 1 and "only 1 of 10 calls were reached" in text
    assert fail_under_exit(Summary(runs=10, passed=9, not_reached=1), 90)[0] == 0


def test_a_rig_that_could_not_place_a_call_is_exit_2_even_when_the_share_passes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = rig_failed_batch(tmp_path)
    summary = summarise(out)
    assert (summary.reached, summary.rig_failed, summary.not_reached) == (10, 1, 0)
    assert cli.main(["gate", str(out), "--rate", "0.5", "--confidence", "0.5"]) == 2
    assert "could not run: the rig could not place 1 of 10" in capsys.readouterr().err
    assert fail_under_exit(summary, 50)[0] == 2
    assert cli.main(["report", str(out), "--summary-only", "--fail-under", "50"]) == 2
    page = tmp_path / "p.html"
    assert (
        cli.main(
            ["acceptance", str(out), "--out", str(page), "--claim", "0.5", "--allow-no-manifest"]
        )
        == 2
    )


@pytest.mark.parametrize(
    "refused",
    [
        NumberNotAllowed("'+447700900123' is not on the list; nothing was sent to the carrier"),
        CallNotConnected("public_url is not set: Twilio needs an address it can reach"),
    ],
)
def test_the_director_writes_a_rig_connect_failure_as_the_rigs_not_the_lines(
    refused: Exception,
    bank: ClipBank,  # noqa: F811
) -> None:
    from synthiq_caller.legs.fake import FakeLeg

    class Refusing(FakeLeg):
        async def connect(self) -> None:
            raise refused

    director = Director(scenario(), Refusing([]), bank, turn_settings=FAST)
    result = asyncio.run(director.run())
    assert result.ended.startswith("rig error: could not place the call")
    graded = grade(scenario(), result, None)
    assert (graded.outcome, graded.fault, graded.cause) == ("void", "rig", RIG_CONNECT_FAILED)


def test_a_line_that_rang_and_nobody_spoke_is_not_reached_and_counts_against_the_share() -> None:
    # The same director path, but the far end's doing: not a rig failure.
    result = grade(
        scenario(), record("not answered: CallNotConnected('the media stream never started')"), None
    )
    assert (result.outcome, result.cause) == ("not_reached", "never connected")


def test_an_older_run_file_that_says_not_answered_for_a_rig_refusal_is_read_as_the_rigs() -> None:
    ended = "not answered: NumberNotAllowed('x is not on the list')"
    result = grade(scenario(), record(ended), None)
    assert (result.outcome, result.cause) == ("void", RIG_CONNECT_FAILED)


def test_summary_shows_reached_graded_passed_and_rig_failed(tmp_path: Path) -> None:
    from synthiq_caller.report import render

    text = render(summarise(rig_failed_batch(tmp_path)))
    assert "reached 10, graded 9, passed 9" in text and "rig could not place 1" in text


# --- a carrier that refuses the request is the rig's failure ----------------------------------


async def _place_through_twilio(status: int) -> None:
    """Dial through the real REST client against a carrier answering ``status``."""
    from synthiq_caller.twilio_rest import Credentials, TwilioRest

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": "refused", "code": 21608})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rest = TwilioRest(Credentials("AC1", "t"), client=client)
    try:
        await rest.create_call(
            to="+447700900111",
            from_="+447700900222",
            twiml="<Response/>",
            status_callback="https://h/status/x",
            record=False,
            timeout_s=30,
            time_limit_s=600,
        )
    finally:
        await rest.aclose()


@pytest.mark.parametrize("status", [400, 503])
def test_a_carrier_refusal_is_a_rig_failure_all_the_way_to_exit_2(
    status: int,
    tmp_path: Path,
    bank: ClipBank,  # noqa: F811
) -> None:
    from synthiq_caller.legs.fake import FakeLeg
    from synthiq_caller.twilio_rest import ProviderRefused

    class Dialling(FakeLeg):
        async def connect(self) -> None:
            await _place_through_twilio(status)

    with pytest.raises(ProviderRefused) as caught:
        asyncio.run(_place_through_twilio(status))
    assert caught.value.status_code == status and caught.value.provider == "Twilio"

    director = Director(scenario(), Dialling([]), bank, turn_settings=FAST)
    result = asyncio.run(director.run())
    assert result.ended.startswith("rig error: could not place the call"), result.ended
    graded = grade(scenario(), result, None)
    assert (graded.outcome, graded.fault, graded.cause) == ("void", "rig", RIG_CONNECT_FAILED)

    out = batch_of(tmp_path, [("a", "passed")] * 9)
    stored(out, 10, "a", graded.outcome, cause=graded.cause)
    assert cli.main(["gate", str(out), "--rate", "0.5", "--confidence", "0.5"]) == 2
    assert cli.main(["report", str(out), "--summary-only", "--fail-under", "50"]) == 2


def test_an_older_run_file_that_says_provider_refused_is_read_as_the_rigs() -> None:
    ended = "not answered: ProviderRefused('Twilio refused the request: 400 {}')"
    result = grade(scenario(), record(ended), None)
    assert (result.outcome, result.cause) == ("void", RIG_CONNECT_FAILED)


# --- held-back and unjudged calls refuse --fail-under as they refuse the gate ------------------


def held_back_batch(root: Path, ran: int, held: int, name: str = "h") -> Path:
    from synthiq_caller.jsonio import write_json

    out = batch_of(root, [("a", "passed")] * ran, name=name)
    write_json(
        out / "batch.json",
        {
            "ran": ran,
            "blocked": [{"scenario_file": "a.yaml", "reason": "held back by a guard"}] * held,
        },
    )
    return out


def test_fail_under_refuses_a_batch_that_held_calls_back_as_the_gate_does(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = held_back_batch(tmp_path, 1, 9)
    assert cli.main(["gate", str(out), "--rate", "0.5", "--confidence", "0.5"]) == 1
    capsys.readouterr()
    assert cli.main(["report", str(out), "--summary-only", "--fail-under", "50"]) == 1
    assert "held back" in capsys.readouterr().out
    # The gate's override judges the calls that ran, but held-back calls still count as unjudged
    # there too, so the share needs the gate's other knob.
    allowed = ["--summary-only", "--fail-under", "50", "--allow-held-back"]
    assert cli.main(["report", str(out), *allowed]) == 1
    assert cli.main(["report", str(out), *allowed, "--max-unjudged", "1"]) == 0


def test_fail_under_applies_max_unjudged_with_the_gate_default(tmp_path: Path) -> None:
    out = batch_of(tmp_path, [("a", "passed")] * 8 + [("a", "ungraded")] * 2, name="u")
    assert cli.main(["report", str(out), "--summary-only", "--fail-under", "50"]) == 1
    assert (
        cli.main(
            ["report", str(out), "--summary-only", "--fail-under", "50", "--max-unjudged", "0.3"]
        )
        == 0
    )
