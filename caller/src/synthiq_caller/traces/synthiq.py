"""Reads a call placed to a Synthiq agent back from the Synthiq backend.

Source: ``GET /api/v1/calls/{call_id}`` (``backend/app/api/calls.py``), the endpoint the
dashboard's call page uses, with the same bearer token. ``call_id`` is the call
record's own id, not the carrier's: the backend has no lookup by carrier id.

What that response holds (``CallRecordResponse``): the status, the direction, the
two numbers, the duration, the start, answer and end times, the agent's id and
name, and the transcript as one text with ``[User]: `` and ``[Assistant]: `` labels.

What it does not hold, and so what this reader can never give a grader:

- **Tool calls.** The bridge records them (``AudioTurnRecorder.tool_calls``) and
  sends them only to the OpenTelemetry span tree. No column and no endpoint keeps
  them, and the tool's result is not recorded even there. The rig grades "from the
  agent's own tool results", so there is nothing to grade.
- **Turn timings** (``CallRecord.turns``) and **why the call ended**
  (``CallRecord.termination_reason``): stored, but not in the response.
- **Cost** and **agent version**: stored nowhere on the call record.

So ``read`` waits for the call to finish, checks the record, and then refuses with
``TraceUnavailableError`` saying exactly that. It does not return a trace with an
empty ``tool_calls``: a finished trace with no tool calls reads as "no tool ran",
and a scenario that says a tool must not be called would pass on it.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx

from synthiq_caller.traces.base import Trace
from synthiq_caller.traces.common import TraceUnavailableError

# ``CallStatus`` in backend/app/models/call_record.py: the values after which the record
# no longer changes. ``initiated``, ``ringing`` and ``in_progress`` are not final.
TERMINAL_STATUSES = frozenset({"completed", "failed", "busy", "no_answer", "canceled"})

UNAVAILABLE_REASON = (
    "Synthiq's call API returns no tool calls for a call: GET /api/v1/calls/{id} has the "
    "status, times and transcript only. Tool calls reach the OpenTelemetry trace and are "
    "not stored (and the tool's result is not recorded at all). Turn timings, the "
    "termination reason, cost and the agent version are not in the response either. "
    "The call cannot be graded from tool results until the backend exposes them."
)


def parse_call(record: dict[str, Any], call_ref: str = "") -> Trace:
    """The trace of one call record. Pure: no network.

    Always raises ``TraceUnavailableError``: either the record is not a finished call, or
    it is one and cannot say what the agent's tools did. See the module note.
    """
    ref = call_ref or str(record.get("id") or "")
    status = record.get("status")
    if status not in TERMINAL_STATUSES:
        raise TraceUnavailableError(
            f"Synthiq call {ref} is not finished (status {status!r}); read it again once it ends"
        )
    raise TraceUnavailableError(f"Synthiq call {ref} (status {status}): {UNAVAILABLE_REASON}")


class SynthiqTraceReader:
    def __init__(
        self,
        api_url: str,
        token: str,
        *,
        wait_s: float = 60.0,
        poll_s: float = 2.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api = api_url.rstrip("/")
        self._token = token
        self._wait_s = wait_s
        self._poll_s = poll_s
        self._transport = transport

    async def read(self, call_ref: str) -> Trace:
        """Fetch the call record, waiting for a terminal status, then parse it."""
        try:
            call_id = str(uuid.UUID(call_ref))
        except ValueError:
            raise ValueError(
                f"{call_ref!r} is not a Synthiq call record id (a UUID). The backend cannot "
                "look a call up by its carrier id."
            ) from None
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._wait_s
        async with httpx.AsyncClient(timeout=30, transport=self._transport) as client:
            while True:
                response = await client.get(
                    f"{self._api}/api/v1/calls/{call_id}",
                    headers={"Authorization": f"Bearer {self._token}"},
                )
                if response.status_code == 200:
                    record: dict[str, Any] = response.json()
                    if record.get("status") in TERMINAL_STATUSES:
                        return parse_call(record, call_id)
                elif response.status_code != 404:
                    # 401 and 403 (a bad token) end here: no amount of waiting fixes them.
                    response.raise_for_status()
                if loop.time() >= deadline:
                    break
                await asyncio.sleep(self._poll_s)
        if response.status_code == 404:
            raise RuntimeError(f"Synthiq call record {call_id} not found (404) for this token")
        return parse_call(record, call_id)
