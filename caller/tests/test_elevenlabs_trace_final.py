"""When an ElevenLabs conversation counts as a finished trace (``Trace.final``).

The API reference lists the status values (initiated, in-progress, processing, done, failed)
without describing each. ``done`` is the one value it names as the finished state, and
``processing`` is listed apart from it. ``failed`` has no description of what the record holds,
so it is read but not called final.
"""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from synthiq_caller.traces import elevenlabs
from synthiq_caller.traces.elevenlabs import ElevenLabsTraceReader

FIXTURE = Path(__file__).parent / "fixtures" / "elevenlabs_2ttj.json"


def conversation(status: Any) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(FIXTURE.read_text())
    if status is None:
        data.pop("status", None)
    else:
        data["status"] = status
    return data


STATUSES = [
    ("done", True),
    ("failed", False),
    ("processing", False),
    ("in-progress", False),
    ("initiated", False),
    ("something_new", False),
    (None, False),
]


@pytest.mark.parametrize(("status", "final"), STATUSES)
def test_parse_conversation_final_follows_the_status(status: Any, final: bool) -> None:
    assert elevenlabs.parse_conversation(conversation(status)).final is final


@pytest.mark.parametrize(("status", "final"), STATUSES)
async def test_reader_final_follows_the_status(status: Any, final: bool) -> None:
    async def nap(_: float) -> None:
        return None

    reader = ElevenLabsTraceReader(
        "k",
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=conversation(status))),
        sleep=nap,
        wait_s=0,
    )
    if status in ("done", "failed"):
        assert (await reader.read("c1")).final is final
    else:
        with pytest.raises(elevenlabs.TraceNotFinal):
            await reader.read("c1")
