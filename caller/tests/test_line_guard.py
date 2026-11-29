"""One line, one call at a time; a pause between calls; a cap on how many."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from synthiq_caller import cli
from synthiq_caller.legs.fake_twilio import FakeTwilio
from synthiq_caller.legs.twilio_media import (
    CallNotConnected,
    LineNotFree,
    PhoneConfig,
    TwilioMediaLeg,
)
from synthiq_caller.line_guard import (
    DEFAULT_MAX_CALL_S,
    DEFAULT_MAX_CALLS,
    DEFAULT_MIN_GAP_S,
    LOCK_DIR_ENV,
    MAX_REPEATS,
    LineBusy,
    LineGuard,
    check_call_cap,
    check_durations,
    default_lock_dir,
    from_arguments,
    planned_calls,
)
from synthiq_caller.phone_server import main as phone_main

LINE = "+447700900111"
OTHER = "+447700900333"
FROM = "+447700900222"


def leg_for(fake: FakeTwilio, guard: LineGuard | None, number: str = LINE) -> TwilioMediaLeg:
    return TwilioMediaLeg(
        PhoneConfig(
            to_number=number,
            from_number=FROM,
            public_url="http://127.0.0.1:1",
            listen_host="127.0.0.1",
            listen_port=0,
            allowed_to=(LINE, OTHER),
            line_guard=guard,
        ),
        fake,
        auth_token="t",  # noqa: S106 - a test value
    )


async def test_a_second_hold_on_a_line_in_use_is_refused(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    first = await guard.acquire(LINE)
    with pytest.raises(LineBusy, match="never two calls"):
        await guard.acquire(LINE)
    other = await guard.acquire(OTHER)  # a different line is free
    other.release()
    first.release()
    (await guard.acquire(LINE)).release()  # and the line is free again after release


async def test_another_process_holding_the_line_refuses_the_call(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    ready = tmp_path / "ready"
    script = (
        "import fcntl, os, sys, time\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "os.write(fd, b'1.000 2.000\\n')\n"
        "open(sys.argv[2], 'w').write('x')\n"
        "time.sleep(60)\n"
    )
    tmp_path.mkdir(exist_ok=True)
    holder = subprocess.Popen(  # noqa: S603 - this interpreter, a fixed script
        [sys.executable, "-c", script, str(guard._path(LINE)), str(ready)]  # noqa: SLF001
    )
    try:
        deadline = time.time() + 20
        while not ready.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert ready.exists()
        with pytest.raises(LineBusy):
            await guard.acquire(LINE)
    finally:
        holder.kill()
        holder.wait()
    (await guard.acquire(LINE)).release()  # the kernel dropped the dead holder's lock


async def test_the_gap_between_calls_to_one_number_is_waited_for(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.4)
    (await guard.acquire(LINE)).release()
    started = time.monotonic()
    (await guard.acquire(LINE)).release()
    assert time.monotonic() - started >= 0.3
    started = time.monotonic()
    (await guard.acquire(OTHER)).release()  # another number is not delayed by the first
    assert time.monotonic() - started < 0.3


async def test_a_crashed_call_blocks_the_line_for_the_longest_a_call_can_last(
    tmp_path: Path,
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=1.0, max_call_s=600.0)
    hold = await guard.acquire(LINE, answer_wait_s=75.0)
    # The process dies without releasing: the lock goes, no end time was recorded, and the
    # hang-up may never have reached the carrier, so the line may still be live.
    os.close(hold._descriptor)  # noqa: SLF001
    with pytest.raises(LineBusy, match="never recorded an end") as refused:
        await guard.acquire(LINE, answer_wait_s=75.0)
    assert "676" in str(refused.value)  # 75 + 600 + 1 seconds from the start, stated
    # Past that, the line is free again.
    path = guard._path(LINE)  # noqa: SLF001
    path.write_text(f"{time.time() - 700:.3f} 0.000\n")
    (await guard.acquire(LINE, answer_wait_s=75.0)).release()


async def test_a_clean_release_records_an_end_so_only_the_gap_applies(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    (await guard.acquire(LINE)).release()
    (await guard.acquire(LINE)).release()


async def test_a_symlink_in_the_lock_directory_is_not_followed(tmp_path: Path) -> None:
    target = tmp_path / "precious.txt"
    target.write_text("keep me")
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o700)
    (directory / "line-447700900111.lock").symlink_to(target)
    with pytest.raises(LineBusy, match="symbolic link|not a regular"):
        await LineGuard(directory, min_gap_s=0.0).acquire(LINE)
    assert target.read_text() == "keep me"


async def test_a_lock_directory_that_is_a_symlink_is_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(LineBusy, match="symbolic link"):
        await LineGuard(link, min_gap_s=0.0).acquire(LINE)


@pytest.mark.parametrize("mode", [0o770, 0o707, 0o777, 0o720])
async def test_a_group_or_world_writable_lock_directory_is_refused(
    tmp_path: Path, mode: int
) -> None:
    directory = tmp_path / "locks"
    directory.mkdir()
    directory.chmod(mode)
    with pytest.raises(LineBusy, match="writable"):
        await LineGuard(directory, min_gap_s=0.0).acquire(LINE)


async def test_a_lock_directory_owned_by_someone_else_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "locks"
    directory.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(directory).st_uid + 1)
    with pytest.raises(LineBusy, match="not owned"):
        await LineGuard(directory, min_gap_s=0.0).acquire(LINE)


async def test_the_lock_directory_is_created_private(tmp_path: Path) -> None:
    directory = tmp_path / "made" / "locks"
    (await LineGuard(directory, min_gap_s=0.0).acquire(LINE)).release()
    assert directory.stat().st_mode & 0o077 == 0


async def test_the_leg_locks_the_line_for_the_whole_call_and_frees_it_on_close(
    tmp_path: Path,
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    fake = FakeTwilio(agent_lines=[0.2], answer=False)
    leg = leg_for(fake, guard)
    leg.config.answer_timeout_s = 1
    leg.config.stream_grace_s = 0.0
    await leg.start_server()
    leg.public_url = "http://127.0.0.1:1"
    with pytest.raises(CallNotConnected):
        await leg.connect()  # never answered: the failed call frees the line
    (await guard.acquire(LINE)).release()


async def test_the_leg_refuses_a_busy_line_before_the_carrier_is_told(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    held = await guard.acquire(LINE)
    fake = FakeTwilio(agent_lines=[0.2])
    with pytest.raises(LineNotFree, match="never two calls"):
        await leg_for(fake, guard).connect()
    assert fake.created == []
    held.release()


async def test_a_leg_without_a_line_guard_dials_nothing() -> None:
    fake = FakeTwilio(agent_lines=[0.2])
    with pytest.raises(LineNotFree, match="no line guard"):
        await leg_for(fake, None).connect()
    assert fake.created == []


def test_the_lock_directory_defaults_outside_any_run_directory(tmp_path: Path) -> None:
    assert default_lock_dir({LOCK_DIR_ENV: str(tmp_path / "x")}) == tmp_path / "x"
    assert default_lock_dir({"XDG_STATE_HOME": str(tmp_path)}) == (
        tmp_path / "synthiq-caller" / "line-locks"
    )
    assert DEFAULT_MIN_GAP_S >= 20


def test_the_call_cap_refuses_more_than_the_limit_unless_overridden() -> None:
    check_call_cap(DEFAULT_MAX_CALLS, 1, max_calls=DEFAULT_MAX_CALLS, allow_many=False)
    with pytest.raises(SystemExit, match="--max-calls"):
        check_call_cap(DEFAULT_MAX_CALLS + 1, 1, max_calls=DEFAULT_MAX_CALLS, allow_many=False)
    with pytest.raises(SystemExit, match="--repeats"):
        check_call_cap(
            MAX_REPEATS + 1, MAX_REPEATS + 1, max_calls=DEFAULT_MAX_CALLS, allow_many=False
        )
    check_call_cap(500, 50, max_calls=500, allow_many=True)


def test_a_higher_max_calls_alone_does_not_lift_the_cap() -> None:
    with pytest.raises(SystemExit, match="--allow-many-calls"):
        check_call_cap(500, 1, max_calls=1000, allow_many=False)
    check_call_cap(5, 1, max_calls=5, allow_many=False)  # a lower cap is always fine


def test_calls_are_counted_per_step_of_a_chain() -> None:
    chain = SimpleNamespace(calls=(1, 2, 3, 4, 5))
    scenarios = [("a.json", object())]
    assert planned_calls(scenarios, [("c.json", chain)] * 20, repeats=1) == 101
    assert planned_calls(scenarios, [("c.json", chain)] * 20, repeats=2) == 202
    with pytest.raises(SystemExit, match="--max-calls"):
        check_call_cap(
            planned_calls([], [("c.json", chain)] * 20, repeats=1),
            1,
            max_calls=DEFAULT_MAX_CALLS,
            allow_many=False,
        )


def test_a_phone_batch_over_the_cap_is_refused_before_any_number_is_looked_at(
    tmp_path: Path,
) -> None:
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    (scenarios / "x.json").write_text(
        '{"name": "x", "steps": [{"when": "help", "clips": ["opener.wav"]}]}'
    )
    clips = tmp_path / "clips"
    clips.mkdir()
    arguments = [
        "batch", str(scenarios), "--leg", "phone", "--clips", str(clips),
        "--out", str(tmp_path / "runs"), "--public-url", "https://caller.example.com",
        "--from", FROM, "--to", LINE, "--allowed-numbers", LINE,
        "--repeats", str(DEFAULT_MAX_CALLS + 1),
    ]  # fmt: skip
    with pytest.raises(SystemExit) as stopped:
        cli.main(arguments)
    assert "--repeats" in str(stopped.value.code)
    assert "No call was placed" in str(stopped.value.code)
    assert not (tmp_path / "runs").exists()


# ----- the longest a call can last is enforced, not assumed ------------------


async def test_the_call_is_created_with_a_time_limit_equal_to_the_guards_bound(
    tmp_path: Path,
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=300.0)
    fake = FakeTwilio(agent_lines=[0.2], answer=False)
    leg = leg_for(fake, guard)
    leg.config.answer_timeout_s = 1
    leg.config.stream_grace_s = 0.0
    await leg.start_server()
    leg.public_url = "http://127.0.0.1:1"
    with pytest.raises(CallNotConnected):
        await leg.connect()
    assert fake.created[0]["time_limit_s"] == 300


def test_a_scenario_that_can_outlast_the_bound_is_refused_before_dialling() -> None:
    check_durations([("a.json", 120.0)], answer_wait_s=75.0, max_call_s=DEFAULT_MAX_CALL_S)
    with pytest.raises(SystemExit, match="b.json.*max_seconds"):
        check_durations(
            [("a.json", 120.0), ("b.json", 600.0)],
            answer_wait_s=75.0,
            max_call_s=DEFAULT_MAX_CALL_S,
        )


def test_a_phone_batch_with_a_long_scenario_is_refused_before_any_number_is_looked_at(
    tmp_path: Path,
) -> None:
    scenarios = tmp_path / "scenarios"
    scenarios.mkdir()
    (scenarios / "x.json").write_text(
        '{"name": "x", "max_seconds": 100000, "steps": [{"when": "help", "clips": ["opener.wav"]}]}'
    )
    clips = tmp_path / "clips"
    clips.mkdir()
    arguments = [
        "batch", str(scenarios), "--leg", "phone", "--clips", str(clips),
        "--out", str(tmp_path / "runs"), "--public-url", "https://caller.example.com",
        "--from", FROM, "--to", LINE, "--allowed-numbers", LINE,
    ]  # fmt: skip
    with pytest.raises(SystemExit) as stopped:
        cli.main(arguments)
    assert "max_seconds" in str(stopped.value.code)
    assert not (tmp_path / "runs").exists()


# ----- an end is recorded only when the call is known to be over -------------


async def placed_then_closed(tmp_path: Path, fake: FakeTwilio) -> LineGuard:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = leg_for(fake, guard)
    leg.config.answer_timeout_s = 1
    leg.config.stream_grace_s = 0.0
    await leg.start_server()
    leg.public_url = "http://127.0.0.1:1"
    with pytest.raises(CallNotConnected):
        await leg.connect()
    await leg.close()
    return guard


async def test_a_clean_hangup_records_an_end(tmp_path: Path) -> None:
    guard = await placed_then_closed(tmp_path, FakeTwilio(agent_lines=[0.2], answer=False))
    (await guard.acquire(LINE)).release()


async def test_a_failed_hangup_records_no_end_so_the_crash_bound_applies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeTwilio(agent_lines=[0.2], answer=False, fail_end=True)
    guard = await placed_then_closed(tmp_path, fake)
    with pytest.raises(LineBusy, match="never recorded an end"):
        await guard.acquire(LINE)
    assert "hang-up" in caplog.text


async def test_a_create_that_never_returned_a_call_id_records_no_end(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = leg_for(FakeTwilio(agent_lines=[0.2], fail_create=True), guard)
    await leg.start_server()
    leg.public_url = "http://127.0.0.1:1"
    with pytest.raises(TimeoutError):
        await leg.connect()
    await leg.close()
    with pytest.raises(LineBusy, match="never recorded an end"):
        await guard.acquire(LINE)
    assert "no call id" in caplog.text


async def test_a_call_that_never_got_as_far_as_dialling_leaves_the_line_clean(
    tmp_path: Path,
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    leg = leg_for(FakeTwilio(agent_lines=[0.2]), guard)
    leg.public_url = ""  # refused before the lock is even taken
    with pytest.raises(CallNotConnected):
        await leg.connect()
    (await guard.acquire(LINE)).release()


# ----- the lock directory --------------------------------------------------


async def test_a_relative_lock_directory_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    with pytest.raises(LineBusy, match="absolute"):
        await LineGuard(Path("locks"), min_gap_s=0.0).acquire(LINE)
    assert not (tmp_path / "locks").exists()
    with pytest.raises(SystemExit, match="absolute"):
        from_arguments(SimpleNamespace(line_lock_dir="locks", min_gap=0.0), {})
    with pytest.raises(SystemExit, match="absolute"):
        from_arguments(SimpleNamespace(line_lock_dir="", min_gap=0.0), {"XDG_STATE_HOME": "rel"})


def test_the_single_call_command_refuses_a_long_scenario_before_dialling(
    tmp_path: Path,
) -> None:
    scenario = tmp_path / "scenario.json"
    scenario.write_text(
        '{"name": "x", "max_seconds": 100000, "steps": [{"when": "help", "clips": ["a.wav"]}]}'
    )
    clips = tmp_path / "clips"
    clips.mkdir()
    with pytest.raises(SystemExit) as stopped:
        phone_main(
            [
                "--scenario", str(scenario), "--clips", str(clips), "--out", str(tmp_path / "r"),
                "--from", FROM, "--to", LINE, "--public-url", "https://caller.example.com",
                "--allowed-numbers", LINE,
            ],
            env={"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t"},  # noqa: S106
        )  # fmt: skip
    assert "max_seconds" in str(stopped.value.code)
    assert not (tmp_path / "r").exists()


# ----- an interrupted connect hangs up, and a damaged lock file is not "never called" ----


async def _connect_task_waiting_for_answer(
    tmp_path: Path, fake: FakeTwilio
) -> tuple[LineGuard, asyncio.Task[None]]:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = leg_for(fake, guard)
    leg.config.answer_timeout_s = 30
    leg.config.stream_grace_s = 0.0
    await leg.start_server()
    leg.public_url = "http://127.0.0.1:1"
    task = asyncio.ensure_future(leg.connect())
    for _ in range(200):
        if fake.created:
            break
        await asyncio.sleep(0.01)
    assert fake.created
    return guard, task


async def test_a_cancelled_connect_hangs_up_and_then_frees_the_line(tmp_path: Path) -> None:
    fake = FakeTwilio(agent_lines=[0.2], answer=False)
    guard, task = await _connect_task_waiting_for_answer(tmp_path, fake)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(fake.ended) == 1
    (await guard.acquire(LINE)).release()


async def test_a_cancelled_connect_whose_hangup_fails_leaves_the_line_unsafe(
    tmp_path: Path,
) -> None:
    fake = FakeTwilio(agent_lines=[0.2], answer=False, fail_end=True)
    guard, task = await _connect_task_waiting_for_answer(tmp_path, fake)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(LineBusy):
        await guard.acquire(LINE)


async def test_an_interrupted_connect_hangs_up_too(tmp_path: Path) -> None:
    fake = FakeTwilio(agent_lines=[0.2], answer=False)
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = leg_for(fake, guard)

    async def interrupted() -> None:
        await leg.start_server()
        raise KeyboardInterrupt

    leg._place_call = interrupted  # type: ignore[method-assign]  # noqa: SLF001
    leg.public_url = "http://127.0.0.1:1"
    leg._call_sid = "CA-test"  # noqa: SLF001
    with pytest.raises(KeyboardInterrupt):
        await leg.connect()
    assert fake.ended == ["CA-test"]
    (await guard.acquire(LINE)).release()


async def test_an_interrupted_connect_with_a_failed_hangup_leaves_the_line_unsafe(
    tmp_path: Path,
) -> None:
    fake = FakeTwilio(agent_lines=[0.2], answer=False, fail_end=True)
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    leg = leg_for(fake, guard)

    async def interrupted() -> None:
        await leg.start_server()
        raise KeyboardInterrupt

    leg._place_call = interrupted  # type: ignore[method-assign]  # noqa: SLF001
    leg.public_url = "http://127.0.0.1:1"
    leg._call_sid = "CA-test"  # noqa: SLF001
    with pytest.raises(KeyboardInterrupt):
        await leg.connect()
    with pytest.raises(LineBusy):
        await guard.acquire(LINE)


@pytest.mark.parametrize("content", [b"", b"garbage\n", b"1.0\n", b"nan nan\n", b"\xff\xfe"])
async def test_an_empty_or_unreadable_lock_file_is_unsafe_not_fresh(
    tmp_path: Path, content: bytes
) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    (await guard.acquire(LINE)).release()
    (lock,) = tmp_path.glob("line-*.lock")
    lock.write_bytes(content)
    with pytest.raises(LineBusy, match="never recorded an end"):
        await guard.acquire(LINE)


async def test_the_lock_file_is_never_empty_while_a_call_is_held(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0)
    hold = await guard.acquire(LINE)
    (lock,) = tmp_path.glob("line-*.lock")
    assert lock.stat().st_size > 0
    hold.release()
    assert lock.stat().st_size > 0


async def test_the_busy_hint_does_not_advise_a_bare_delete(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.0, max_call_s=600.0)
    hold = await guard.acquire(LINE)
    hold.release(ended=False)
    with pytest.raises(LineBusy) as caught:
        await guard.acquire(LINE)
    text = str(caught.value)
    assert "no caller process is running" in text
    assert "carrier shows no live call" in text
