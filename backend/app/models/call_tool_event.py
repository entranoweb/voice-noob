"""One tool execution during one call, as the agent's own bridge saw it."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class CallToolEvent(Base):
    """What a tool was asked, what it answered, and whether it worked.

    Written from the single place tools are dispatched
    (``GPTRealtimeSession.handle_function_call_event``), once the tool has
    finished, timed out or raised. ``ok`` is true only when the tool itself
    reported success; a timeout, an exception, a refusal and a tool that
    returned an error are all ``ok = false``.

    ``arguments`` and ``result_summary`` can hold what the caller said (a name,
    a number, a date of birth), so they are treated like the call's transcript:
    secrets are masked and both are size-capped before they are stored (see
    ``app.services.tool_events``), and the rows go with the call record, by
    cascade and by the explicit deletes in erasure and the retention sweep.
    Access is only ever through the owning call record.
    """

    __tablename__ = "call_tool_events"
    __table_args__ = (Index("ix_call_tool_events_call_started", "call_record_id", "started_at"),)

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_record_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("call_records.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tool_name: Mapped[str] = mapped_column(String(100), nullable=False)
    arguments: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        comment="Arguments the model passed, secrets masked and size-capped",
    )
    result_summary: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="The tool's result as JSON text, secrets masked, capped"
    )
    ok: Mapped[bool] = mapped_column(
        Boolean, nullable=False, comment="True only if the tool reported success"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    offset_ms: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        comment="Milliseconds from call_records.started_at to when the tool started",
    )
    duration_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
