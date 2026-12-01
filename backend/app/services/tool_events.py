"""Persist each tool execution of a call, without ever risking the call.

``record_tool_event`` is called from the one function every channel dispatches
tools through. It writes on its own short database session, swallows and counts
any failure, and decides ``ok`` conservatively: only a result that says
``success: true`` and carries no error is recorded as a success.

What is stored can contain what the caller said, so it is minimised first:
values under secret-looking keys are masked, long strings are shortened, and the
whole is capped. The rows share the call record's life: they are deleted with
it (cascade, erasure, the retention sweep).
"""

import asyncio
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import structlog

from app.db.session import DbScope
from app.models.call_tool_event import CallToolEvent
from app.monitoring.metrics import TOOL_EVENTS_DROPPED
from app.services.call_context import CallContext

logger = structlog.get_logger()

MASK = "[redacted]"
MAX_STRING_CHARS = 500
MAX_ARGUMENTS_CHARS = 4000
MAX_RESULT_CHARS = 4000
MAX_ERROR_CHARS = 500
MAX_DEPTH = 6
MAX_ITEMS = 50
WRITE_TIMEOUT_S = 5.0
_SECRET_KEY = re.compile(
    r"(api[_-]?key|secret|token|passw|authorization|credential|bearer|cvv|card|private[_-]?key)",
    re.IGNORECASE,
)


def _clean(value: Any, depth: int = 0) -> Any:
    if depth > MAX_DEPTH:
        return "[too deep]"
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= MAX_ITEMS:
                out["_truncated"] = True
                break
            name = str(key)[:100]
            out[name] = MASK if _SECRET_KEY.search(name) else _clean(item, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [_clean(item, depth + 1) for item in value[:MAX_ITEMS]]
        if len(value) > MAX_ITEMS:
            items.append("[truncated]")
        return items
    if isinstance(value, str):
        return value if len(value) <= MAX_STRING_CHARS else value[:MAX_STRING_CHARS] + "...[cut]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:MAX_STRING_CHARS]


def sanitize_arguments(arguments: Any) -> dict[str, Any]:
    """Arguments as storable JSON: secrets masked, strings and total size capped."""
    cleaned = _clean(arguments if isinstance(arguments, Mapping) else {"_value": arguments})
    text = json.dumps(cleaned, default=str)
    if len(text) > MAX_ARGUMENTS_CHARS:
        return {"_truncated": True, "preview": text[:MAX_ARGUMENTS_CHARS]}
    return dict(cleaned)


def summarize_result(result: Any) -> str:
    """The tool's result as capped JSON text with secret-keyed values masked."""
    text = json.dumps(_clean(result), default=str)
    return text if len(text) <= MAX_RESULT_CHARS else text[:MAX_RESULT_CHARS] + "...[cut]"


def result_ok(result: Mapping[str, Any]) -> bool:
    """True only when the tool said it worked. Absence of evidence is not success."""
    return result.get("success") is True and not result.get("error")


async def record_tool_event(
    db_scope: DbScope | None,
    call_context: CallContext | None,
    *,
    tool_name: str,
    arguments: Any,
    result: Mapping[str, Any] | None,
    exception: BaseException | None = None,
    started_at: datetime,
    duration_ms: float,
) -> None:
    """Store one tool execution against the call. Never raises.

    Does nothing when there is no call record to attach to (the browser test
    page, the embed widget, QA): those channels have no call to read back.
    """
    if call_context is None or call_context.call_record_id is None:
        return
    if db_scope is None:
        # Only a session of its own is ever written to; the call's shared one is not.
        logger.warning("tool_event_skipped_no_db_scope", tool_name=str(tool_name)[:100])
        TOOL_EVENTS_DROPPED.inc()
        return
    try:
        error: str | None
        summary: str | None
        if exception is not None:
            ok, error = False, type(exception).__name__
            summary = None
        else:
            body = result or {}
            ok = result_ok(body)
            err = body.get("error")
            error = str(err)[:MAX_ERROR_CHARS] if err else None
            if not ok and error is None:
                error = "tool did not report success"
            summary = summarize_result(body)
        call_started = call_context.call_started_at
        if call_started is not None and call_started.tzinfo is None:
            call_started = call_started.replace(tzinfo=UTC)
        offset_ms = (
            max(0, int((started_at - call_started).total_seconds() * 1000)) if call_started else 0
        )
        event = CallToolEvent(
            call_record_id=call_context.call_record_id,
            tool_name=str(tool_name)[:100] or "unknown",
            arguments=sanitize_arguments(arguments),
            result_summary=summary,
            ok=ok,
            error=error,
            started_at=started_at.astimezone(UTC),
            offset_ms=offset_ms,
            duration_ms=max(0, int(duration_ms)),
        )
        async with asyncio.timeout(WRITE_TIMEOUT_S), db_scope() as db:
            db.add(event)
            await db.commit()
    except Exception as exc:
        TOOL_EVENTS_DROPPED.inc()
        logger.error(  # noqa: TRY400 - the call goes on; the type is enough
            "tool_event_not_recorded", tool_name=str(tool_name)[:100], error_type=type(exc).__name__
        )
