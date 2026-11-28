"""A selection that matches nothing is "could not run" (exit 2), never a pass and never a 1.

Exit 0 passed, 1 a gate was not met, 2 the command could not run (cli_guard). Each test
asserts the exit CODE itself, an ``ERROR:`` line, and that no leg (phone or direct) was
opened and no file was written first. No call is placed and no network is used.
"""

import json
from pathlib import Path
from typing import Any

import pytest
from test_completeness import baseline_of, planned
from test_manifest import LOOKUP, SCRIPT, rehearse
from test_post_merge_review import write_clips

from synthiq_caller import cli, phone_batch


class Opened(AssertionError):
    """Raised by a stand-in for anything that would open a leg."""


ARMED = {"on": False}


@pytest.fixture(autouse=True)
def no_leg_may_open(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every way to open a leg records itself and fails once armed (setup runs are not armed)."""
    opened: list[str] = []
    ARMED["on"] = False

    def forbid(owner: Any, name: str) -> None:
        real = getattr(owner, name)

        def opener(*args: Any, **kwargs: Any) -> Any:
            if not ARMED["on"]:
                return real(*args, **kwargs)
            opened.append(name)
            raise Opened(name)

        monkeypatch.setattr(owner, name, opener)

    for name in ("_build", "_build_fake", "_reread_reader"):
        forbid(cli, name)
    for name in ("open_phone_batch", "environment"):
        forbid(phone_batch, name)
    return opened


def rehearsed(tmp_path: Path) -> Path:
    """A real rehearsal directory, made before the guard is armed."""
    out = rehearse(tmp_path)
    ARMED["on"] = True
    return out


def batch_arguments(tmp_path: Path, scenarios: Path, *extra: str, leg: str = "fake") -> list[str]:
    (tmp_path / "agent.json").write_text(json.dumps(SCRIPT), encoding="utf-8")
    arguments = ["batch", str(scenarios), "--leg", leg, "--clips", str(write_clips(tmp_path / "b"))]
    arguments += ["--out", str(tmp_path / "out"), "--settle", "0"]
    if leg == "fake":
        arguments += ["--fake-agent", str(tmp_path / "agent.json")]
    return [*arguments, *extra]


def one_scenario(tmp_path: Path) -> Path:
    directory = tmp_path / "set"
    directory.mkdir(exist_ok=True)
    (directory / "lookup.json").write_text(json.dumps(LOOKUP), encoding="utf-8")
    return directory


def refused(
    arguments: list[str], capsys: pytest.CaptureFixture[str], opened: list[str], _why: str = ""
) -> None:
    ARMED["on"] = True
    assert cli.main(arguments) == 2
    assert "ERROR:" in capsys.readouterr().err
    assert opened == [], f"a leg was opened before the stop: {opened}"


def test_batch_of_an_empty_directory_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    (tmp_path / "empty").mkdir()
    refused(batch_arguments(tmp_path, tmp_path / "empty"), capsys, no_leg_may_open, "empty")
    assert not (tmp_path / "out").exists()


def test_batch_only_that_matches_nothing_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    scenarios = one_scenario(tmp_path)
    arguments = batch_arguments(tmp_path, scenarios, "--only", "no-such-file")
    refused(arguments, capsys, no_leg_may_open, "filter")
    assert not (tmp_path / "out").exists()


def test_batch_dry_run_of_nothing_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    scenarios = one_scenario(tmp_path)
    arguments = batch_arguments(tmp_path, scenarios, "--only", "no-such-file", "--dry-run")
    refused(arguments, capsys, no_leg_may_open, "dry run")


def test_batch_of_zero_repeats_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    arguments = batch_arguments(tmp_path, one_scenario(tmp_path), "--repeats", "0")
    refused(arguments, capsys, no_leg_may_open, "zero repeats")
    assert not (tmp_path / "out").exists()


def test_phone_batch_of_nothing_stops_before_the_phone_leg_opens(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    scenarios = one_scenario(tmp_path)
    arguments = batch_arguments(tmp_path, scenarios, "--only", "no-such-file", leg="phone")
    refused(arguments, capsys, no_leg_may_open, "phone")
    assert not (tmp_path / "out").exists()


def test_regrade_of_scenarios_matching_no_run_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    out = rehearsed(tmp_path)
    before = {p.name: p.read_bytes() for p in out.glob("*.json")}
    other = tmp_path / "other"
    other.mkdir()
    (other / "different-name.json").write_text(json.dumps(LOOKUP), encoding="utf-8")
    arguments = ["regrade", str(out), "--scenarios", str(other), "--reread"]
    refused(arguments, capsys, no_leg_may_open, "regrade")
    assert before == {p.name: p.read_bytes() for p in out.glob("*.json")}


def test_regrade_with_an_empty_scenario_directory_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    out = rehearsed(tmp_path)
    (tmp_path / "none").mkdir()
    refused(
        ["regrade", str(out), "--scenarios", str(tmp_path / "none")], capsys, no_leg_may_open, ""
    )


def test_regrade_of_a_directory_with_no_runs_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    (tmp_path / "runs").mkdir()
    arguments = ["regrade", str(tmp_path / "runs"), "--scenarios", str(one_scenario(tmp_path))]
    refused(arguments, capsys, no_leg_may_open, "no runs")


@pytest.mark.parametrize(
    "command",
    [
        ["report", "{d}"],
        ["report", "{d}", "--summary-only"],
        ["gate", "{d}"],
        ["scorecard", "{d}", "--out", "{o}"],
        ["baseline", "{d}", "--out", "{o}"],
        ["compare", "{d}", "--baseline", "{o}"],
    ],
)
@pytest.mark.parametrize("shape", ["empty", "missing"])
def test_reading_a_directory_with_no_runs_is_exit_2(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    no_leg_may_open: list[str],
    command: list[str],
    shape: str,
) -> None:
    directory = tmp_path / "runs"
    if shape == "empty":
        directory.mkdir()
    # A real baseline, so only the guard on the empty directory can stop compare.
    stored = baseline_of(planned(tmp_path / "good", ["passed"] * 3), tmp_path)
    scorecard = tmp_path / "card.html"
    arguments = [
        a.replace("{d}", str(directory)).replace(
            "{o}", str(stored if command[0] == "compare" else scorecard)
        )
        for a in command
    ]
    assert cli.main(arguments) == 2, command
    assert "ERROR:" in capsys.readouterr().err
    assert not scorecard.exists()


@pytest.mark.parametrize("shape", ["empty", "missing"])
@pytest.mark.parametrize("strict", [[], ["--strict"]])
def test_validate_of_nothing_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], shape: str, strict: list[str]
) -> None:
    directory = tmp_path / "set"
    if shape == "empty":
        directory.mkdir()
    assert cli.main(["validate", str(directory), *strict]) == 2
    captured = capsys.readouterr()
    assert "ERROR:" in captured.out + captured.err


def test_run_of_a_scenario_file_that_is_not_there_is_exit_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    arguments = ["run", str(tmp_path / "gone.json"), "--leg", "elevenlabs-socket", "--agent", "x"]
    arguments += ["--out", str(tmp_path / "o")]
    arguments += ["--clips", str(write_clips(tmp_path / "b"))]
    refused(arguments, capsys, no_leg_may_open, "run")


def test_run_with_zero_repeats_is_exit_2_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], no_leg_may_open: list[str]
) -> None:
    scenario = tmp_path / "lookup.json"
    scenario.write_text(json.dumps(LOOKUP), encoding="utf-8")
    arguments = ["run", str(scenario), "--leg", "elevenlabs-socket", "--agent", "x"]
    arguments += ["--clips", str(write_clips(tmp_path / "b")), "--repeats", "0"]
    arguments += ["--out", str(tmp_path / "out")]
    refused(arguments, capsys, no_leg_may_open)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("command", ["scorecard", "acceptance"])
def test_one_empty_directory_among_several_is_exit_2_and_named(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    good = planned(tmp_path / "good", ["passed"] * 3)
    empty = tmp_path / "empty-one"
    empty.mkdir()
    arguments = [command, str(good), str(empty), "--out", str(tmp_path / "page.html")]
    if command == "acceptance":
        arguments += ["--claim", "0.5"]
    assert cli.main(arguments) == 2
    captured = capsys.readouterr()
    assert "empty-one" in captured.out + captured.err
    assert not (tmp_path / "page.html").exists()
