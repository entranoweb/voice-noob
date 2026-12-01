"""Call history API routes."""

import uuid
from datetime import datetime
from typing import Any

import structlog
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import ColumnElement, case, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.auth import CurrentUser, user_id_to_uuid
from app.core.ownership import parse_uuid
from app.db.session import get_db
from app.models.agent import Agent
from app.models.call_record import CallRecord
from app.models.call_tool_event import CallToolEvent
from app.models.contact import Contact
from app.services.qa.call_metrics import metrics_for_call

router = APIRouter(prefix="/api/v1/calls", tags=["calls"])
logger = structlog.get_logger()


# =============================================================================
# Pydantic Models
# =============================================================================


class CallRecordResponse(BaseModel):
    """Call record response."""

    id: str
    provider: str
    provider_call_id: str
    agent_id: str | None
    agent_name: str | None = None
    contact_id: int | None
    contact_name: str | None = None
    workspace_id: str | None = None
    workspace_name: str | None = None
    direction: str
    status: str
    from_number: str
    to_number: str
    duration_seconds: int
    recording_url: str | None
    transcript: str | None
    started_at: datetime
    answered_at: datetime | None
    ended_at: datetime | None

    model_config = {"from_attributes": True}


class ToolEventResponse(BaseModel):
    """One tool execution during a call.

    ``ok`` is true only when the tool itself reported success: a timeout, an
    exception, a refused tool and a tool that returned an error are all false.
    ``arguments`` and ``result_summary`` have secrets masked and are size-capped.
    ``offset_ms`` counts from the call record's ``started_at``.
    """

    tool_name: str
    arguments: dict[str, Any]
    result_summary: str | None
    ok: bool
    error: str | None
    started_at: datetime
    offset_ms: int
    duration_ms: int

    model_config = {"from_attributes": True}


class CallRecordDetailResponse(CallRecordResponse):
    """One call, with what the list leaves out.

    ``turns`` is null when no audio was recorded (not the same as ``[]``);
    ``termination_reason`` is null when nothing observed why the call ended.
    ``tool_events`` is every tool execution recorded for the call, oldest first;
    a call from before tool events were stored has none, which does not mean no
    tool ran. Cost and agent version are not stored per call and are not here.
    """

    turns: list[dict[str, Any]] | None = None
    termination_reason: str | None = None
    tool_events: list[ToolEventResponse] = []


class MetricScoreResponse(BaseModel):
    """One metric's result for one call.

    ``value`` of ``null`` means the metric could not be measured for this call —
    no audio, or no ground truth to compare against. It is deliberately distinct
    from ``0.0``, which means measured and bad. A client that renders the two the
    same way is reporting a failure that did not happen.
    """

    metric: str
    version: str
    category: str
    kind: str
    value: float | None
    passed: bool | None
    unit: str | None
    detail: dict[str, Any]


class CallMetricsResponse(BaseModel):
    """Every metric computed for one real call."""

    call_id: str
    outcome: str
    trustworthy: bool
    has_audio: bool
    scores: list[MetricScoreResponse]
    invalid_reasons: list[str]


class CallRecordListResponse(BaseModel):
    """Paginated call records response."""

    calls: list[CallRecordResponse]
    total: int
    page: int
    page_size: int
    total_pages: int


# =============================================================================
# Call History Endpoints
# =============================================================================


def _like_pattern(text: str) -> str:
    """Contains-pattern for ILIKE with the user's own % and _ taken literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _list_filters(
    *,
    user_id: int,
    agent_id: str | None,
    workspace_id: str | None,
    direction: str | None,
    status: str | None,
    search: str | None,
) -> list[ColumnElement[bool]]:
    """WHERE conditions for the call list, beyond the owner check."""
    filters: list[ColumnElement[bool]] = []
    if agent_id:
        filters.append(CallRecord.agent_id == parse_uuid(agent_id, "Agent"))
    if workspace_id:
        filters.append(CallRecord.workspace_id == parse_uuid(workspace_id, "Workspace"))
    if direction:
        filters.append(CallRecord.direction == direction)
    if status:
        filters.append(CallRecord.status == status)
    term = (search or "").replace("\x00", "").strip()
    if term:
        pattern = _like_pattern(term)
        full_name = func.trim(Contact.first_name + " " + func.coalesce(Contact.last_name, ""))
        filters.append(
            or_(
                CallRecord.from_number.ilike(pattern, escape="\\"),
                CallRecord.to_number.ilike(pattern, escape="\\"),
                CallRecord.agent_id.in_(
                    select(Agent.id).where(
                        Agent.user_id == user_id, Agent.name.ilike(pattern, escape="\\")
                    )
                ),
                CallRecord.contact_id.in_(
                    select(Contact.id).where(
                        Contact.user_id == user_id, full_name.ilike(pattern, escape="\\")
                    )
                ),
            )
        )
    return filters


@router.get("", response_model=CallRecordListResponse)
async def list_calls(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    agent_id: str | None = Query(default=None, description="Filter by agent ID"),
    workspace_id: str | None = Query(default=None, description="Filter by workspace ID"),
    direction: str | None = Query(
        default=None, description="Filter by direction: inbound or outbound"
    ),
    status: str | None = Query(default=None, description="Filter by status"),
    search: str | None = Query(
        default=None,
        max_length=100,
        description="Case-insensitive match on agent name, contact name or either number",
    ),
) -> CallRecordListResponse:
    """List call records for the current user.

    Args:
        current_user: Authenticated user
        db: Database session
        page: Page number (1-indexed)
        page_size: Number of records per page
        agent_id: Optional filter by agent ID
        direction: Optional filter by direction
        status: Optional filter by status
        search: Optional text matched against agent name, contact name and numbers

    Returns:
        Paginated list of call records
    """
    log = logger.bind(user_id=current_user.id)
    log.info("listing_calls", page=page, page_size=page_size)

    # Build query with eager loading to prevent N+1 queries
    user_uuid = user_id_to_uuid(current_user.id)
    query = (
        select(CallRecord)
        .where(CallRecord.user_id == user_uuid)
        .options(
            selectinload(CallRecord.agent),
            selectinload(CallRecord.contact),
            selectinload(CallRecord.workspace),
        )
    )

    # Apply filters. The count and the page share one list, so they cannot disagree.
    filters = _list_filters(
        user_id=current_user.id,
        agent_id=agent_id,
        workspace_id=workspace_id,
        direction=direction,
        status=status,
        search=search,
    )
    query = query.where(*filters)

    # Get total count
    count_query = select(func.count(CallRecord.id)).where(CallRecord.user_id == user_uuid, *filters)

    count_result = await db.execute(count_query)
    total = count_result.scalar_one()

    # Apply pagination and ordering
    offset = (page - 1) * page_size
    query = query.order_by(desc(CallRecord.started_at)).offset(offset).limit(page_size)

    result = await db.execute(query)
    records = result.scalars().all()

    # Build response with agent, contact, and workspace names
    calls = []
    for record in records:
        agent_name = None
        contact_name = None
        workspace_name = None

        if record.agent:
            agent_name = record.agent.name
        if record.contact:
            contact_name = f"{record.contact.first_name} {record.contact.last_name or ''}".strip()
        if record.workspace:
            workspace_name = record.workspace.name

        calls.append(
            CallRecordResponse(
                id=str(record.id),
                provider=record.provider,
                provider_call_id=record.provider_call_id,
                agent_id=str(record.agent_id) if record.agent_id else None,
                agent_name=agent_name,
                contact_id=record.contact_id,
                contact_name=contact_name,
                workspace_id=str(record.workspace_id) if record.workspace_id else None,
                workspace_name=workspace_name,
                direction=record.direction,
                status=record.status,
                from_number=record.from_number,
                to_number=record.to_number,
                duration_seconds=record.duration_seconds,
                recording_url=record.recording_url,
                transcript=record.transcript,
                started_at=record.started_at,
                answered_at=record.answered_at,
                ended_at=record.ended_at,
            )
        )

    total_pages = (total + page_size - 1) // page_size

    return CallRecordListResponse(
        calls=calls,
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


class CallStatsResponse(BaseModel):
    """Figures over every call the user has, computed in the database."""

    total_calls: int
    completed_calls: int
    inbound_calls: int
    outbound_calls: int
    total_duration_seconds: int
    # Over every call, whatever its status. 0 when there are no calls.
    average_duration_seconds: float


# Declared before "/{call_id}" so "stats" is not read as a call id.
@router.get("/stats", response_model=CallStatsResponse)
async def get_call_stats(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> CallStatsResponse:
    """Counts and average duration over all of the current user's calls.

    The dashboard used to work these out from the five newest calls it had
    loaded for its list, which is not the population the figures are labelled as.
    """
    user_uuid = user_id_to_uuid(current_user.id)
    row = (
        await db.execute(
            select(
                func.count(CallRecord.id),
                func.coalesce(func.sum(case((CallRecord.status == "completed", 1), else_=0)), 0),
                func.coalesce(func.sum(case((CallRecord.direction == "inbound", 1), else_=0)), 0),
                func.coalesce(func.sum(case((CallRecord.direction == "outbound", 1), else_=0)), 0),
                func.coalesce(func.sum(CallRecord.duration_seconds), 0),
            ).where(CallRecord.user_id == user_uuid)
        )
    ).one()
    total, completed, inbound, outbound, duration = (int(value) for value in row)
    return CallStatsResponse(
        total_calls=total,
        completed_calls=completed,
        inbound_calls=inbound,
        outbound_calls=outbound,
        total_duration_seconds=duration,
        average_duration_seconds=round(duration / total, 1) if total else 0.0,
    )


async def _detail(db: AsyncSession, record: CallRecord) -> CallRecordDetailResponse:
    """The full response for a call the caller has already been shown to own."""
    events = (
        (
            await db.execute(
                select(CallToolEvent)
                .where(CallToolEvent.call_record_id == record.id)
                .order_by(CallToolEvent.started_at, CallToolEvent.created_at)
            )
        )
        .scalars()
        .all()
    )
    contact_name = None
    if record.contact:
        contact_name = f"{record.contact.first_name} {record.contact.last_name or ''}".strip()
    return CallRecordDetailResponse(
        id=str(record.id),
        provider=record.provider,
        provider_call_id=record.provider_call_id,
        agent_id=str(record.agent_id) if record.agent_id else None,
        agent_name=record.agent.name if record.agent else None,
        contact_id=record.contact_id,
        contact_name=contact_name,
        workspace_id=str(record.workspace_id) if record.workspace_id else None,
        workspace_name=record.workspace.name if record.workspace else None,
        direction=record.direction,
        status=record.status,
        from_number=record.from_number,
        to_number=record.to_number,
        duration_seconds=record.duration_seconds,
        recording_url=record.recording_url,
        transcript=record.transcript,
        started_at=record.started_at,
        answered_at=record.answered_at,
        ended_at=record.ended_at,
        turns=record.turns,
        termination_reason=record.termination_reason,
        tool_events=[ToolEventResponse.model_validate(event) for event in events],
    )


# Declared before "/{call_id}" so "by-provider" is not read as a call id.
@router.get("/by-provider/{provider_call_id}", response_model=CallRecordDetailResponse)
async def get_call_by_provider_id(
    provider_call_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    provider: str | None = Query(default=None, description="telnyx or twilio, to disambiguate"),
) -> CallRecordDetailResponse:
    """Look a call up by the carrier's own call id.

    Only the current user's calls are searched, so another tenant's call is a
    404 exactly like one that does not exist. If the id matches more than one of
    the user's calls (the same id on two carriers) this is a 409 naming the
    ``provider`` query parameter, never a guess.
    """
    user_uuid = user_id_to_uuid(current_user.id)
    query = select(CallRecord).where(
        CallRecord.provider_call_id == provider_call_id,
        CallRecord.user_id == user_uuid,
    )
    if provider:
        query = query.where(CallRecord.provider == provider)
    records = (await db.execute(query.limit(2))).scalars().all()
    if not records:
        raise HTTPException(status_code=404, detail="Call record not found")
    if len(records) > 1:
        raise HTTPException(
            status_code=409,
            detail="More than one call has this carrier id; pass ?provider=telnyx or twilio",
        )
    return await _detail(db, records[0])


@router.get("/{call_id}", response_model=CallRecordDetailResponse)
async def get_call(
    call_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> CallRecordDetailResponse:
    """Get a specific call record, with its turns, end reason and tool events.

    Args:
        call_id: Call record ID
        current_user: Authenticated user
        db: Database session

    Returns:
        Call record details
    """
    log = logger.bind(user_id=current_user.id, call_id=call_id)
    log.info("getting_call")

    user_uuid = user_id_to_uuid(current_user.id)
    result = await db.execute(
        select(CallRecord).where(
            CallRecord.id == parse_uuid(call_id, "Call record"),
            CallRecord.user_id == user_uuid,
        )
    )
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Call record not found")

    return await _detail(db, record)


@router.get("/{call_id}/metrics", response_model=CallMetricsResponse)
async def get_call_metrics(
    call_id: uuid.UUID,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> CallMetricsResponse:
    """Compute the metric suite for one real call.

    Only some metrics can say anything about a call that was not a simulation:
    latency and interruptions are measured off the live bridge, while word error
    rate needs to know what the caller meant to say and a human caller has no
    script. Those report ``value: null`` rather than a zero — see
    ``app.services.qa.call_metrics`` for why the distinction is load-bearing.
    """
    log = logger.bind(user_id=current_user.id, call_id=call_id)

    user_uuid = user_id_to_uuid(current_user.id)
    result = await db.execute(
        select(CallRecord).where(
            CallRecord.id == call_id,
            CallRecord.user_id == user_uuid,
        )
    )
    record = result.scalar_one_or_none()

    if not record:
        raise HTTPException(status_code=404, detail="Call record not found")

    results = metrics_for_call(record)
    log.info("call_metrics_computed", outcome=results.outcome.value)

    return CallMetricsResponse(
        call_id=str(record.id),
        outcome=results.outcome.value,
        trustworthy=results.trustworthy,
        # `is not None`, not truthiness: a null column means no audio was
        # recorded, while an empty list means audio was recorded and produced no
        # turns. Collapsing them is the same mistake as reporting an unmeasured
        # metric as zero.
        has_audio=record.turns is not None,
        scores=[
            MetricScoreResponse(
                metric=score.metric,
                version=score.version,
                category=score.category.value,
                kind=score.kind.value,
                value=score.value,
                passed=score.passed,
                unit=score.unit,
                detail=score.detail,
            )
            for score in results.scores
        ],
        invalid_reasons=list(results.invalid_reasons),
    )


@router.get("/agent/{agent_id}/stats")
async def get_agent_call_stats(
    agent_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
) -> dict[str, int | float]:
    """Get call statistics for an agent.

    Args:
        agent_id: Agent ID
        current_user: Authenticated user
        db: Database session

    Returns:
        Call statistics for the agent
    """
    log = logger.bind(user_id=current_user.id, agent_id=agent_id)
    log.info("getting_agent_call_stats")

    user_uuid = user_id_to_uuid(current_user.id)
    # Get all calls for this agent
    result = await db.execute(
        select(CallRecord).where(
            CallRecord.agent_id == parse_uuid(agent_id, "Agent"),
            CallRecord.user_id == user_uuid,
        )
    )
    records = result.scalars().all()

    total_calls = len(records)
    total_duration = sum(r.duration_seconds for r in records)
    completed_calls = sum(1 for r in records if r.status == "completed")
    inbound_calls = sum(1 for r in records if r.direction == "inbound")
    outbound_calls = sum(1 for r in records if r.direction == "outbound")

    avg_duration = total_duration / total_calls if total_calls > 0 else 0

    return {
        "total_calls": total_calls,
        "completed_calls": completed_calls,
        "inbound_calls": inbound_calls,
        "outbound_calls": outbound_calls,
        "total_duration_seconds": total_duration,
        "average_duration_seconds": round(avg_duration, 1),
    }
