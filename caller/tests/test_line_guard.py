"""One line, one call at a time; a pause between calls; a cap on how many."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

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
    DEFAULT_MAX_CALLS,
    DEFAULT_MIN_GAP_S,
    LOCK_DIR_ENV,
    MAX_REPEATS,
    LineBusy,
    LineGuard,
    check_call_cap,
    default_lock_dir,
)

LINE = "+441111111111"
OTHER = "+443333333333"
FROM = "+442222222222"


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


async def test_a_call_that_crashed_still_counts_as_a_recent_call(tmp_path: Path) -> None:
    guard = LineGuard(tmp_path, min_gap_s=0.4)
    hold = await guard.acquire(LINE)
    # The process dies without releasing: the descriptor closes, the time written at start stays.
    os.close(hold._descriptor)  # noqa: SLF001
    started = time.monotonic()
    (await guard.acquire(LINE)).release()
    assert time.monotonic() - started >= 0.2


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
        check_call_cap(MAX_REPEATS + 1, MAX_REPEATS + 1, max_calls=500, allow_many=False)
    check_call_cap(500, 50, max_calls=500, allow_many=True)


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
