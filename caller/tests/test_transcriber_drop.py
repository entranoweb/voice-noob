"""A transcriber that drops mid-call is the rig's outage, never a verdict on the agent."""

import asyncio
import json
from pathlib import Path

import pytest
from test_phone_leg import TOKEN, write_clip
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from synthiq_caller.clips import ClipBank
from synthiq_caller.director import Director
from synthiq_caller.grading import Grade, grade
from synthiq_caller.legs.fake_twilio import FakeTwilio
from synthiq_caller.legs.twilio_media import PhoneConfig, TwilioMediaLeg
from synthiq_caller.scenario import parse_scenario
from synthiq_caller.traces.base import Trace
from synthiq_caller.transcribe import DeepgramTranscriber
from synthiq_caller.turns import TurnSettings

FAST = TurnSettings(hangover_s=0.25, audio_start_wait_s=0.6, min_speech_s=0.06)
LINES = {
    5: "Hi, how can I help?",
    60: "What is your date of birth?",
    130: "And your mobile number?",
}


def final(text: str) -> str:
    return json.dumps(
        {"type": "Results", "is_final": True, "channel": {"alternatives": [{"transcript": text}]}}
    )


class DroppingSocket:
    """A Deepgram socket that answers on schedule, then dies after ``drop_after`` frames."""

    def __init__(self, drop_after: int) -> None:
        self.frames = 0
        self.drop_after = drop_after
        self.queue: asyncio.Queue[str] = asyncio.Queue()

    async def send(self, message: str | bytes) -> None:
        if not isinstance(message, bytes):
            return
        self.frames += 1
        if self.frames in LINES:
            self.queue.put_nowait(final(LINES[self.frames]))
        if self.frames > self.drop_after:
            raise ConnectionClosedError(Close(1006, "drop"), None)

    async def close(self) -> None:
        return None

    def __aiter__(self):  # type: ignore[no-untyped-def]
        return self._lines()

    async def _lines(self):  # type: ignore[no-untyped-def]
        while True:
            yield await self.queue.get()


async def run_call(
    tmp_path: Path, drop_after: int, never_says: list[str] | None = None
) -> tuple[str, Grade]:
    for name, seconds in (("opener.wav", 0.4), ("dob.wav", 0.5)):
        write_clip(tmp_path, name, seconds)
    scenario = parse_scenario(
        {
            "name": "drop",
            "persona": {"facts": {"date_of_birth": "1987-07-05"}},
            "steps": [
                {"when": "how can i help", "clips": ["opener.wav"]},
                {"when": "date of birth", "clips": ["dob.wav"], "field": "date_of_birth"},
            ],
            "hangup_after": "mobile number",
            "max_seconds": 20,
            "expect": {"agent_says": ["date of birth"], "agent_never_says": never_says or []},
        }
    )
    socket = DroppingSocket(drop_after)

    async def connect(url: str, headers: dict[str, str]) -> DroppingSocket:
        return socket

    transcriber = DeepgramTranscriber("key", connect=connect, keepalive_s=0.05)
    fake = FakeTwilio(agent_lines=[0.5, 0.5, 0.4], patience_s=4.0)
    leg = TwilioMediaLeg(
        PhoneConfig(
            to_number="+447700900001",
            from_number="+447700900002",
            listen_host="127.0.0.1",
            listen_port=0,
            dry_run=True,
            stream_grace_s=0.0,
        ),
        fake,
        auth_token=TOKEN,
        transcriber=transcriber,
    )
    port = await leg.start_server()
    leg.public_url = f"http://127.0.0.1:{port}"
    bank = ClipBank(tmp_path, allow_unknown_provenance=True, allow_missing_consent=True)
    record = await Director(scenario, leg, bank, turn_settings=FAST).run()
    await fake.wait_finished()
    trace = Trace(call_ref="x", tool_calls=[], step_path=[], final=True)
    return record.ended, grade(scenario, record, trace)


@pytest.mark.parametrize("drop_after", [40, 120])
async def test_a_transcriber_drop_voids_the_call_with_fault_rig(
    tmp_path: Path, drop_after: int
) -> None:
    ended, graded = await run_call(tmp_path, drop_after)
    assert graded.outcome == "void"
    assert graded.fault == "rig"
    assert "transcri" in graded.reason.lower()
    assert ended.startswith("rig error")


async def test_a_transcriber_that_never_drops_is_graded_as_before(tmp_path: Path) -> None:
    ended, graded = await run_call(tmp_path, 10**9)
    # The call connected and the agent was heard: a real verdict, not a rig void
    # and not "never connected".
    assert not ended.startswith(("not answered", "rig error"))
    assert graded.outcome == "passed"
    assert graded.fault != "rig"
    assert any(c.passed for c in graded.checks if "date of birth" in c.what)


class ErrorSocket(DroppingSocket):
    """Keeps accepting audio but tells the caller, once, that it cannot go on."""

    async def send(self, message: str | bytes) -> None:
        if isinstance(message, bytes):
            self.frames += 1
            if self.frames == 30:
                self.queue.put_nowait(json.dumps({"type": "Error", "description": "no credit"}))


async def test_a_transcriber_error_message_is_read_and_voids_the_call(tmp_path: Path) -> None:
    from synthiq_caller import transcribe

    sockets: list[ErrorSocket] = []

    async def connect(url: str, headers: dict[str, str]) -> ErrorSocket:
        sockets.append(ErrorSocket(10**9))
        return sockets[0]

    original = transcribe.DeepgramTranscriber.__init__

    def patched(self, key, **kwargs):  # type: ignore[no-untyped-def]
        kwargs["connect"] = connect
        original(self, key, **kwargs)

    transcribe.DeepgramTranscriber.__init__ = patched  # type: ignore[method-assign]
    try:
        ended, graded = await run_call(tmp_path, 10**9, never_says=["mobile number"])
    finally:
        transcribe.DeepgramTranscriber.__init__ = original  # type: ignore[method-assign]
    assert graded.outcome == "void"
    assert graded.fault == "rig"
    assert "no credit" in graded.reason
    # nothing the agent "never said" may be reported as held
    assert not any(c.passed for c in graded.checks if "mobile number" in c.what)


async def test_a_dead_transcriber_never_lets_agent_never_says_pass(tmp_path: Path) -> None:
    _, graded = await run_call(tmp_path, 40, never_says=["password"])
    assert graded.outcome == "void"
    assert not any(c.passed for c in graded.checks if "password" in c.what)
