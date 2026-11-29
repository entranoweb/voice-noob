"""PC9: run files are written whole or not at all; a torn file is named; a batch can be resumed.

No call is placed and no network is used: batches are rehearsals through the real command
line, and a crash is simulated by making the write path fail part-way.
"""

import asyncio
import json
import os
import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from test_manifest import LOOKUP, SCRIPT, stored
from test_post_merge_review import write_clips

from synthiq_caller import attempts, batchlock, cli, completeness, line_guard
from synthiq_caller.jsonio import write_json, write_new_json
from synthiq_caller.line_guard import LineGuard

NAMES = [f"{n:02d}-case.json" for n in range(1, 5)]


# --- atomic writes -------------------------------------------------------------------------


class Crash(RuntimeError):
    """Stands in for the process dying part-way through a write."""


def die_at(monkeypatch: pytest.MonkeyPatch, step: str) -> None:
    """Make the process "die" at one step of a write: while flushing, or at the rename."""

    def boom(*_: Any, **__: Any) -> None:
        raise Crash(f"killed at {step}")

    if step == "fsync":
        # The bytes may be half on the disk: nothing has been renamed yet.
        monkeypatch.setattr(os, "fsync", boom)
    else:
        monkeypatch.setattr(os, "replace", boom)
        monkeypatch.setattr(os, "link", boom)


def visible(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir())


@pytest.mark.parametrize("step", ["fsync", "rename"])
def test_a_crash_while_replacing_a_file_leaves_the_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    path = tmp_path / "run-001.json"
    write_json(path, {"version": "old", "pad": "x" * 500})
    before = path.read_bytes()
    die_at(monkeypatch, step)
    with pytest.raises(Crash):
        write_json(path, {"version": "new", "pad": "y" * 500})
    assert path.read_bytes() == before
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == "old"
    assert visible(tmp_path) == ["run-001.json"]  # no half-written temp file left behind


@pytest.mark.parametrize("step", ["fsync", "rename"])
def test_a_crash_while_writing_a_new_run_leaves_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    path = tmp_path / "run-002.json"
    die_at(monkeypatch, step)
    with pytest.raises(Crash):
        write_new_json(path, {"version": "new", "pad": "y" * 500})
    assert visible(tmp_path) == []


def test_a_finished_write_is_the_whole_new_file(tmp_path: Path) -> None:
    path = tmp_path / "run-001.json"
    write_json(path, {"v": 1})
    write_json(path, {"v": 2, "text": "I’m sorry"})
    assert json.loads(path.read_text(encoding="utf-8")) == {"v": 2, "text": "I’m sorry"}
    assert "I’m sorry" in path.read_text(encoding="utf-8")  # real characters, not ’
    assert visible(tmp_path) == ["run-001.json"]


def test_a_stored_run_is_still_never_replaced_by_a_new_one(tmp_path: Path) -> None:
    path = tmp_path / "run-001.json"
    write_new_json(path, {"v": 1})
    with pytest.raises(FileExistsError):
        write_new_json(path, {"v": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == {"v": 1}
    assert visible(tmp_path) == ["run-001.json"]


def test_the_file_and_then_its_directory_are_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced: list[bool] = []
    real = os.fsync

    def spy(fd: int) -> None:
        synced.append(os.path.isdir(f"/proc/self/fd/{fd}"))
        real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    write_json(tmp_path / "run-001.json", {"v": 1})
    if not Path("/proc/self/fd").exists():  # pragma: no cover - not Linux
        pytest.skip("no /proc to tell a directory descriptor from a file's")
    assert synced == [False, True]  # the file, then the directory entry that names it


# --- unreadable files are named ------------------------------------------------------------


def rehearsed(root: Path, *extra: str, count: int = 3) -> tuple[int, Path]:
    bank = write_clips(root / "bank")
    (root / "set").mkdir(exist_ok=True)
    for name in NAMES[:count]:
        (root / "set" / name).write_text(json.dumps({**LOOKUP, "name": name}), encoding="utf-8")
    (root / "agent.json").write_text(json.dumps(SCRIPT), encoding="utf-8")
    out = root / "runs"
    arguments = ["batch", str(root / "set"), "--leg", "fake", "--clips", str(bank)]
    arguments += ["--out", str(out), "--settle", "0", "--fake-agent", str(root / "agent.json")]
    return cli.main([*arguments, *extra]), out


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One finished rehearsal of three calls, made once (a fake call takes seconds)."""
    root = tmp_path_factory.mktemp("template")
    code, _ = rehearsed(root)
    assert code == 0
    return root


@pytest.fixture
def work(template: Path, tmp_path: Path) -> Path:
    """A private copy of the finished rehearsal: ``work/set``, ``work/bank``, ``work/runs``."""
    root = tmp_path / "work"
    shutil.copytree(template, root)
    return root


def tear(path: Path, how: str) -> None:
    text = path.read_text(encoding="utf-8")
    path.write_text({"half": text[: len(text) // 2], "empty": ""}[how], encoding="utf-8")


@pytest.mark.parametrize(
    "command",
    [
        ["report", "{d}"],
        ["scorecard", "{d}", "--out", "{o}/card.html"],
        ["gate", "{d}"],
    ],
)
def test_every_torn_run_file_is_named_with_its_reason(
    work: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    out = work / "runs"
    tear(out / "run-001.json", "half")
    tear(out / "run-003.json", "empty")
    capsys.readouterr()
    args = [part.format(d=out, o=work) for part in command]
    assert cli.main(args) == 2
    shown = capsys.readouterr()
    text = shown.out + shown.err
    assert "Traceback" not in text
    assert "run-001.json" in text and "not valid JSON" in text
    assert "run-003.json" in text and "empty" in text
    assert "run-002.json" not in text


def test_regrade_names_every_torn_run_file(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = work / "runs"
    tear(out / "run-002.json", "half")
    tear(out / "run-003.json", "half")
    capsys.readouterr()
    code = cli.main(["regrade", str(out), "--scenarios", str(work / "set")])
    shown = capsys.readouterr()
    assert code == 2
    text = shown.out + shown.err
    assert "Traceback" not in text
    assert "run-002.json" in text and "run-003.json" in text and "not valid JSON" in text


def test_a_run_missing_what_the_report_needs_is_named_not_a_key_error(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = work / "runs"
    path = out / "run-002.json"
    document = json.loads(path.read_text(encoding="utf-8"))
    del document["grade"]
    path.write_text(json.dumps(document), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["report", str(out)]) == 2
    shown = capsys.readouterr()
    assert "KeyError" not in shown.out + shown.err
    assert "run-002.json" in shown.out + shown.err and "grade" in shown.out + shown.err


def test_the_batch_record_that_cannot_be_read_is_named(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = work / "runs"
    tear(out / "batch.json", "half")
    capsys.readouterr()
    assert cli.main(["report", str(out)]) == 2
    assert "batch.json" in capsys.readouterr().out


def test_the_name_budget_file_that_cannot_be_read_is_named(tmp_path: Path) -> None:
    from synthiq_caller.batch import NameBudget

    path = tmp_path / "budget.json"
    path.write_text('{"a": [1', encoding="utf-8")
    with pytest.raises(completeness.Unreadable, match="budget.json"):
        NameBudget(path=path)


# --- resume --------------------------------------------------------------------------------


def run_files(out: Path) -> list[str]:
    return sorted(p.name for p in out.glob("run-*.json"))


def interrupted(
    root: Path, *, lose: tuple[int, ...] = (3,), kill: bool = True, placed: bool = False
) -> Path:
    """A batch of three that stopped: the runs in ``lose`` never got stored.

    Their calls were never started, so their attempt notes go too. ``placed=True`` keeps the
    notes: the call was started and the process died before the run was written.
    """
    out = root / "runs"
    for number in lose:
        path = out / f"run-{number:03d}.json"
        if not placed:
            made = json.loads(path.read_text(encoding="utf-8"))
            (out / attempts._name("run", made["scenario_file"], made["repeat"])).unlink()
        path.unlink()
    (out / "batch.json").unlink()
    document = stored(out, "manifest.json")
    entry = document["entries"][0]
    entry["status"] = "running" if kill else "interrupted"
    entry["ended"] = None
    write_json(out / "manifest.json", document)
    return out


def resume(root: Path, out: Path, *extra: str) -> int:
    arguments = ["batch", str(root / "set"), "--leg", "fake", "--clips", str(root / "bank")]
    arguments += ["--resume", str(out), "--settle", "0"]
    arguments += ["--fake-agent", str(root / "agent.json")]
    return cli.main([*arguments, *extra])


def test_resume_places_only_the_missing_runs(
    work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = interrupted(work)
    kept = {name: (out / name).read_bytes() for name in run_files(out)}
    assert sorted(kept) == ["run-001.json", "run-002.json"]
    dialled: list[str] = []
    real = cli._build_fake

    def counting(args: Any, scenario_file: str) -> Any:
        dialled.append(scenario_file)  # a leg is built for every call that is placed
        return real(args, scenario_file)

    monkeypatch.setattr(cli, "_build_fake", counting)
    code = resume(work, out)
    assert code == 0, capsys.readouterr().err
    assert dialled == [NAMES[2]]  # one call, not three
    assert run_files(out) == ["run-001.json", "run-002.json", "run-003.json"]
    for name, data in kept.items():
        assert (out / name).read_bytes() == data  # completed calls are untouched
    assert completeness.check(out).status == completeness.COMPLETE
    entries = stored(out, "manifest.json")["entries"]
    assert [e["id"] for e in entries] == ["b001"]  # the same batch, not a second one
    assert entries[0]["status"] == "finished"
    assert stored(out, "batch.json")["ran"] == 3
    third = json.loads((out / "run-003.json").read_text(encoding="utf-8"))
    assert third["scenario_file"] == NAMES[2] and third["batch"] == "b001"


def test_resume_works_after_an_interrupted_batch_too(work: Path) -> None:
    out = interrupted(work, lose=(2, 3), kill=False)
    assert resume(work, out) == 0
    assert run_files(out) == ["run-001.json", "run-002.json", "run-003.json"]
    assert completeness.check(out).status == completeness.COMPLETE


def test_resume_of_a_complete_batch_places_nothing_and_says_so(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = work / "runs"
    before = {name: (out / name).read_bytes() for name in run_files(out)}
    capsys.readouterr()
    assert resume(work, out) == 2
    assert "nothing to resume" in (capsys.readouterr().err).lower()
    assert {name: (out / name).read_bytes() for name in run_files(out)} == before


@pytest.mark.parametrize(
    "extra, what",
    [
        (["--repeats", "2"], "repeats"),
        (["--allow-mutating", "registers"], "allow_mutating"),
        (["--target-label", "another target"], "target"),
    ],
)
def test_resume_refuses_when_the_settings_differ(
    work: Path, capsys: pytest.CaptureFixture[str], extra: list[str], what: str
) -> None:
    out = interrupted(work)
    before = run_files(out)
    capsys.readouterr()
    assert resume(work, out, *extra) == 2
    shown = capsys.readouterr()
    assert "ERROR" in shown.err and what in shown.err
    assert "Traceback" not in shown.err
    assert run_files(out) == before  # nothing was placed


def test_resume_refuses_when_a_scenario_was_edited(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(work)
    edited = work / "set" / NAMES[0]
    edited.write_text(json.dumps({**LOOKUP, "name": NAMES[0], "max_seconds": 21}))
    capsys.readouterr()
    assert resume(work, out) == 2
    shown = capsys.readouterr().err
    assert NAMES[0] in shown and "scenario" in shown
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_refuses_when_a_scenario_was_added(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(work)
    (work / "set" / NAMES[3]).write_text(json.dumps({**LOOKUP, "name": NAMES[3]}))
    capsys.readouterr()
    assert resume(work, out) == 2
    assert NAMES[3] in capsys.readouterr().err
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_refuses_a_batch_with_no_stored_fingerprint(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(work)
    document = stored(out, "manifest.json")
    del document["entries"][0]["fingerprint"]
    write_json(out / "manifest.json", document)
    capsys.readouterr()
    assert resume(work, out) == 2
    assert "fingerprint" in capsys.readouterr().err
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_never_redials_a_chain_that_was_cut_off_part_way(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(work)
    document = stored(out, "manifest.json")
    entry = document["entries"][0]
    entry["plan"]["units"].append({"file": "chain-a.json", "repeat": 1, "kind": "chain"})
    # A call of the chain was stored; the chain itself never was.
    run = json.loads((out / "run-001.json").read_text(encoding="utf-8"))
    run["chain"] = {"file": "chain-a.json", "name": "a", "id": "first"}
    write_json(out / "run-001.json", completeness.stamp(run))
    write_json(out / "manifest.json", document)
    capsys.readouterr()
    assert resume(work, out) == 2
    err = capsys.readouterr().err
    assert "chain-a.json" in err and "re-dial" in err
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_over_a_torn_run_file_names_it_and_places_nothing(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(work)
    tear(out / "run-002.json", "half")
    capsys.readouterr()
    assert resume(work, out) == 2
    shown = capsys.readouterr()
    assert "run-002.json" in shown.out + shown.err
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_over_a_directory_with_no_batch_is_refused(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    empty = work / "empty"
    empty.mkdir()
    capsys.readouterr()
    assert resume(work, empty) == 2
    assert "nothing to resume" in capsys.readouterr().err.lower()


def test_resume_and_out_must_agree(work: Path, capsys: pytest.CaptureFixture[str]) -> None:
    out = interrupted(work)
    capsys.readouterr()
    assert resume(work, out, "--out", str(work / "elsewhere")) == 2
    assert "--out" in capsys.readouterr().err
    assert not (work / "elsewhere").exists()


TO = "+447700900002"
FROM = "+447700900001"


@pytest.fixture
def phone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """A three-call phone batch whose line is held, so every call is refused before the carrier.

    The line lock is held by this test, so each call ends ``LineNotFree``: stored, and nothing
    dialled. No network is used and no Twilio client is ever asked to place a call.
    """
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "AC1")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "t")  # noqa: S105 - a test value
    root = tmp_path / "phone"
    write_clips(root / "bank")
    (root / "set").mkdir(parents=True)
    for name in NAMES[:3]:
        (root / "set" / name).write_text(json.dumps({**LOOKUP, "name": name}), encoding="utf-8")
    locks = tmp_path / "locks"
    locks.mkdir(mode=0o700)
    loop = asyncio.new_event_loop()
    hold = loop.run_until_complete(LineGuard(locks, 0.0).acquire(TO))

    def arguments(*extra: str) -> list[str]:
        base = ["batch", str(root / "set"), "--leg", "phone", "--clips", str(root / "bank")]
        base += ["--from", FROM, "--to", TO, "--allowed-numbers", TO, "--no-trace"]
        base += ["--public-url", "https://example.invalid", "--transcriber", "none"]
        base += ["--port", "0", "--line-lock-dir", str(locks), "--settle", "0"]
        return [*base, *extra]

    assert cli.main(arguments("--out", str(root / "runs"))) == 0
    yield SimpleNamespace(root=root, out=root / "runs", arguments=arguments, hold=hold, locks=locks)
    hold.release(ended=False)
    loop.close()


def test_resume_counts_only_the_calls_still_to_place_against_the_cap(
    phone: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(phone.root, lose=(3,))
    # three were planned, one is left: a cap of one allows it, as a fresh batch of one would be
    assert cli.main(phone.arguments("--resume", str(out), "--max-calls", "1")) == 0
    assert run_files(out) == ["run-001.json", "run-002.json", "run-003.json"]
    assert "1 to place" in capsys.readouterr().out


def test_resume_over_the_cap_is_refused_before_a_number_is_looked_at(phone: Any) -> None:
    out = interrupted(phone.root, lose=(2, 3))
    with pytest.raises(SystemExit) as stopped:
        cli.main(phone.arguments("--resume", str(out), "--max-calls", "1"))
    assert "--max-calls" in str(stopped.value.code)
    assert "No call was placed" in str(stopped.value.code)
    assert run_files(out) == ["run-001.json"]  # nothing was placed or stored


def test_resume_counts_each_step_of_a_chain_against_the_cap() -> None:
    chain = SimpleNamespace(calls=(1, 2, 3, 4))
    units = [
        {"file": "c.json", "repeat": 2, "kind": "chain"},
        {"file": "a.json", "repeat": 2, "kind": "run"},
    ]
    assert line_guard.remaining_calls(units, [("c.json", chain)]) == 5
    assert line_guard.remaining_calls([], [("c.json", chain)]) == 0


def test_resume_goes_through_the_line_guard_like_a_fresh_batch(phone: Any) -> None:
    out = interrupted(phone.root, lose=(3,))
    # the line is still held: the resumed call must be refused by the lock, never dialled
    assert cli.main(phone.arguments("--resume", str(out))) == 0
    run = json.loads((out / "run-003.json").read_text(encoding="utf-8"))
    assert "LineNotFree" in json.dumps(run)
    assert "nothing was sent to the carrier" in json.dumps(run)


def test_resume_gives_every_call_the_guard_built_from_its_own_flags(
    phone: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from synthiq_caller import phone_batch

    seen: list[line_guard.LineGuard | None] = []
    real = phone_batch.open_phone_batch

    def spy(*args: Any, **kwargs: Any) -> Any:
        batch = real(*args, **kwargs)
        seen.append(batch.make_leg()[0].config.line_guard)  # type: ignore[attr-defined]
        return batch

    monkeypatch.setattr(phone_batch, "open_phone_batch", spy)
    out = interrupted(phone.root, lose=(3,))
    assert cli.main(phone.arguments("--resume", str(out), "--min-gap", "37")) == 0
    assert seen and seen[0] is not None
    assert seen[0].min_gap_s == 37.0 and seen[0].lock_dir == phone.locks


# --- a call placed whose run was never stored is not placed again ---------------------------


def counted_legs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    dialled: list[str] = []
    real = cli._build_fake

    def counting(args: Any, scenario_file: str) -> Any:
        dialled.append(scenario_file)
        return real(args, scenario_file)

    monkeypatch.setattr(cli, "_build_fake", counting)
    return dialled


def test_the_attempt_is_on_disk_before_the_leg_is_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[list[str]] = []
    real = cli._build_fake

    def looking(args: Any, scenario_file: str) -> Any:
        seen.append(sorted(p.name for p in (tmp_path / "runs").glob("attempt-*.json")))
        return real(args, scenario_file)

    monkeypatch.setattr(cli, "_build_fake", looking)
    code, out = rehearsed(tmp_path, count=2)
    assert code == 0
    assert [len(names) for names in seen] == [1, 2]  # each call's note exists as it is placed
    note = json.loads((out / seen[0][0]).read_text(encoding="utf-8"))
    assert note["kind"] == "run" and note["file"] == NAMES[0] and note["repeat"] == 1


def stored_then_died(work: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Place the third call and die as its run file is written: a call that may have rung."""
    out = interrupted(work, placed=True)
    from synthiq_caller import batch

    def die(*_: Any, **__: Any) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(batch, "write_new_run", die)
    assert resume(work, out, "--redial-unrecorded") == 130
    monkeypatch.undo()
    assert run_files(out) == ["run-001.json", "run-002.json"]
    assert (out / attempts._name("run", NAMES[2], 1)).exists()
    return out


def test_resume_does_not_redial_a_call_that_was_started_but_never_stored(
    work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = stored_then_died(work, monkeypatch)
    dialled = counted_legs(monkeypatch)
    capsys.readouterr()
    resume(work, out)
    shown = capsys.readouterr().out
    assert dialled == []  # no leg was built for it: nothing was dialled
    assert run_files(out) == ["run-001.json", "run-002.json"]
    assert "placed, outcome not recorded" in shown or "NOT dialled again" in shown
    assert "not placed again" not in shown
    held = stored(out, "manifest.json")["entries"][0]["held_back"]
    assert [h["file"] for h in held] == [NAMES[2]]
    assert "outcome not recorded" in held[0]["reason"]
    blocked = stored(out, "batch.json")["blocked"]
    assert [b["scenario_file"] for b in blocked] == [NAMES[2]]  # counted in the summary


def test_another_batchs_attempt_note_is_not_this_batchs(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Batch b001 placed every slot in this directory; b002 began here and stopped before any.

    The old notes are keyed by the same slots, but they belong to b001: resuming b002 must
    place its three calls, not skip them as "placed, outcome not recorded".
    """
    out = work / "runs"
    (out / "batch.json").unlink()
    document = stored(out, "manifest.json")
    second = json.loads(json.dumps(document["entries"][0]))
    second["id"], second["status"], second["ended"] = "b002", "running", None
    document["entries"].append(second)
    write_json(out / "manifest.json", document)
    dialled = counted_legs(monkeypatch)
    assert resume(work, out) == 0
    assert sorted(dialled) == sorted(NAMES[:3])  # none skipped on b001's notes
    blocked = stored(out, "batch.json").get("blocked", [])
    assert blocked == []


def test_redial_unrecorded_dials_it_again_when_asked(
    work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = stored_then_died(work, monkeypatch)
    dialled = counted_legs(monkeypatch)
    assert resume(work, out, "--redial-unrecorded") == 0
    assert dialled == [NAMES[2]]
    assert run_files(out) == ["run-001.json", "run-002.json", "run-003.json"]


def test_redial_unrecorded_without_resume_is_refused(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    code = cli.main(
        [
            "batch",
            str(work / "set"),
            "--clips",
            str(work / "bank"),
            "--leg",
            "fake",
            "--out",
            str(work / "new"),
            "--redial-unrecorded",
        ]
    )
    assert code == 2 and "--resume" in capsys.readouterr().err
    assert not (work / "new").exists()


def test_a_batch_directory_takes_one_process_at_a_time(
    work: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    out = interrupted(work)
    dialled = counted_legs(monkeypatch)
    capsys.readouterr()
    with batchlock.hold(out):
        assert resume(work, out) == 2
    shown = capsys.readouterr().err
    assert "ERROR" in shown and "another batch is running" in shown
    assert dialled == [] and run_files(out) == ["run-001.json", "run-002.json"]
    assert resume(work, out) == 0  # released with the first process: the next can go


def test_a_fresh_batch_into_a_held_directory_is_refused_too(
    work: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = work / "held"
    capsys.readouterr()
    with batchlock.hold(out):
        code = cli.main(
            [
                "batch",
                str(work / "set"),
                "--clips",
                str(work / "bank"),
                "--out",
                str(out),
                "--leg",
                "fake",
            ]
        )
        # Checked while the holder still has the directory: the refused batch wrote nothing.
        assert code == 2 and "another batch is running" in capsys.readouterr().err
        assert list(out.iterdir()) == []
    assert not out.exists()  # the holder created it empty and left no directory behind


def test_resume_refuses_another_phone_target(
    phone: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(phone.root, lose=(3,))
    arguments = phone.arguments("--resume", str(out))
    other = "+447700900004"
    arguments[arguments.index("--to") + 1] = other
    arguments[arguments.index("--allowed-numbers") + 1] = f"{TO},{other}"
    capsys.readouterr()
    assert cli.main(arguments) == 2
    shown = capsys.readouterr().err
    assert "phone.to" in shown and "ERROR" in shown
    assert run_files(out) == ["run-001.json", "run-002.json"]  # nothing was placed


@pytest.mark.parametrize(
    "flag, value, key",
    [
        ("--from", "+447700900005", "phone.from"),
        ("--public-url", "https://other.example.invalid", "phone.public_url"),
    ],
)
def test_resume_refuses_another_phone_setting(
    phone: Any, capsys: pytest.CaptureFixture[str], flag: str, value: str, key: str
) -> None:
    out = interrupted(phone.root, lose=(3,))
    arguments = phone.arguments("--resume", str(out))
    arguments[arguments.index(flag) + 1] = value
    capsys.readouterr()
    assert cli.main(arguments) == 2
    assert key in capsys.readouterr().err
    assert run_files(out) == ["run-001.json", "run-002.json"]


def test_resume_refuses_a_changed_allow_list_or_recording_flag(
    phone: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    out = interrupted(phone.root, lose=(3,))
    capsys.readouterr()
    assert cli.main(phone.arguments("--resume", str(out), "--no-record")) == 2
    assert "phone.record" in capsys.readouterr().err
    assert cli.main(phone.arguments("--resume", str(out), "--no-audio")) == 2
    assert "phone.audio" in capsys.readouterr().err
    arguments = phone.arguments("--resume", str(out))
    arguments[arguments.index("--allowed-numbers") + 1] = f"{TO},+447700900004"
    assert cli.main(arguments) == 2
    assert "phone.allowed_numbers" in capsys.readouterr().err


@pytest.mark.parametrize(
    "command", [["report", "{d}"], ["gate", "{d}"], ["scorecard", "{d}", "--out", "{o}/card.html"]]
)
def test_a_chain_file_of_the_wrong_shape_is_named_not_a_key_error(
    work: Path, capsys: pytest.CaptureFixture[str], command: list[str]
) -> None:
    out = work / "runs"
    (out / "chain-abc-1.json").write_text(
        json.dumps({"chain": "x", "calls": [1]}), encoding="utf-8"
    )
    capsys.readouterr()
    assert cli.main([part.format(d=out, o=work) for part in command]) == 2
    shown = capsys.readouterr()
    text = shown.out + shown.err
    assert "Traceback" not in text and "KeyError" not in text and "TypeError" not in text
    assert "chain-abc-1.json" in text
