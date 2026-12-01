"""Writes the Synthiq call-record fixtures from the backend's own Pydantic model.

Run from backend/ (DEBUG=true skips the settings checks a throwaway run lacks):
  DEBUG=true uv run --all-extras --frozen python \\
    ../caller/scripts/synthiq_call_record_fixtures.py ../caller/tests/fixtures
"""

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.api.calls import CallRecordResponse


def make(**kw):
    base = dict(
        id="6f1c2a52-8d0e-4c53-9a43-1d6f0c1b7a10",
        provider="telnyx",
        provider_call_id="v3:example-call-control-id",
        agent_id="0b8e7d44-3f2a-4b6e-8c1d-52a9e4f7c301",
        agent_name="Example agent",
        contact_id=None,
        workspace_id=None,
        direction="inbound",
        status="completed",
        from_number="+447700900123",
        to_number="+447700900456",
        duration_seconds=42,
        recording_url=None,
        transcript="[Assistant]: Hello, how can I help?\n\n[User]: I would like to book.",
        started_at=datetime(2026, 11, 30, 10, 0, 0, tzinfo=UTC),
        answered_at=datetime(2026, 11, 30, 10, 0, 3, tzinfo=UTC),
        ended_at=datetime(2026, 11, 30, 10, 0, 45, tzinfo=UTC),
    )
    base.update(kw)
    return CallRecordResponse(**base).model_dump(mode="json")


out = sys.argv[1]
fx = {
    "completed": make(),
    "in_progress": make(status="in_progress", ended_at=None, duration_seconds=0, transcript=None),
}
for k, v in fx.items():
    Path(out, f"synthiq_call_record_{k}.json").write_text(json.dumps(v, indent=2) + "\n")
schema = CallRecordResponse.model_json_schema()
Path(out, "synthiq_call_record_fields.json").write_text(
    json.dumps(sorted(schema["properties"]), indent=2) + "\n"
)
