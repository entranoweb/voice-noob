"""Outbound dialling limits that hold across every worker process.

Both limits are counted from rows in Postgres while holding a row lock, the same
mechanism the campaign dialer uses for ``max_concurrent_calls``: the count and
the write that spends it are one transaction, so a dialer loop in every gunicorn
worker (and the manual dial endpoint) cannot each read the same count and all go.

* **Calls per minute** (per campaign). Outbound call records written for the
  campaign's contacts in the last 60 s, under the campaign row lock.
* **Concurrent outbound calls per workspace.** Outbound call records of the
  workspace that are still live, under the workspace row lock.

Redis is not involved, so a Redis outage neither loosens nor tightens either
limit. If Postgres is unreachable nothing can be claimed, so nothing is dialled:
the limits fail closed.

Inbound calls are not counted against, or refused by, the workspace cap. They are
bounded by the global admission cap (``call_admission``), and refusing a caller
because the same workspace is busy dialling out would turn away a customer.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import and_, func, or_, select

from app.core.config import settings
from app.models.call_record import CallDirection, CallRecord, CallStatus
from app.models.campaign import CampaignContact
from app.models.workspace import Workspace

if TYPE_CHECKING:
    import uuid

    from sqlalchemy.ext.asyncio import AsyncSession

RATE_WINDOW = timedelta(seconds=60)
# A call record still initiated/ringing this long after it was made is not on a line.
RINGING_WINDOW = timedelta(minutes=10)
LOST_CALLBACK_MARGIN = timedelta(minutes=10)

LIVE_STATUSES = (CallStatus.INITIATED.value, CallStatus.RINGING.value, CallStatus.IN_PROGRESS.value)


def default_workspace_cap() -> int:
    """The default per-workspace outbound cap, 0 when disabled."""
    return max(0, settings.MAX_OUTBOUND_CALLS_PER_WORKSPACE)


def effective_workspace_cap(workspace: Workspace | None) -> int:
    """This workspace's cap: its own override, else the default. 0 means no cap."""
    if workspace is not None and workspace.max_concurrent_outbound_calls is not None:
        return max(0, workspace.max_concurrent_outbound_calls)
    return default_workspace_cap()


async def lock_workspace(db: AsyncSession, workspace_id: uuid.UUID) -> Workspace | None:
    """Lock the workspace row until this transaction ends (waits, briefly, for another dialer)."""
    return (
        await db.execute(
            select(Workspace)
            .where(Workspace.id == workspace_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


async def outbound_in_flight(db: AsyncSession, workspace_id: uuid.UUID) -> int:
    """Outbound calls of this workspace that may still hold a line."""
    now = datetime.now(UTC)
    running_for = timedelta(seconds=settings.CALL_MAX_DURATION_S) + LOST_CALLBACK_MARGIN
    count = (
        await db.execute(
            select(func.count(CallRecord.id)).where(
                CallRecord.workspace_id == workspace_id,
                CallRecord.direction == CallDirection.OUTBOUND.value,
                CallRecord.ended_at.is_(None),
                CallRecord.status.in_(LIVE_STATUSES),
                or_(
                    and_(
                        CallRecord.status.in_(
                            [CallStatus.INITIATED.value, CallStatus.RINGING.value]
                        ),
                        CallRecord.created_at >= now - RINGING_WINDOW,
                    ),
                    and_(
                        CallRecord.status == CallStatus.IN_PROGRESS.value,
                        CallRecord.created_at >= now - running_for,
                    ),
                ),
            )
        )
    ).scalar()
    return int(count or 0)


async def workspace_free_lines(
    db: AsyncSession, workspace: Workspace | None, ws_id: uuid.UUID
) -> int | None:
    """Outbound lines this workspace may still open, ``None`` when it has no cap.

    The caller must hold the workspace lock (``lock_workspace``) from this call
    until it has committed the call records it is about to write.
    """
    cap = effective_workspace_cap(workspace)
    if cap == 0:
        return None
    return max(0, cap - await outbound_in_flight(db, ws_id))


async def campaign_calls_in_window(db: AsyncSession, campaign_id: uuid.UUID) -> int:
    """Calls this campaign has started in the last minute, from any worker."""
    count = (
        await db.execute(
            select(func.count(CallRecord.id))
            .join(CampaignContact, CampaignContact.id == CallRecord.campaign_contact_id)
            .where(
                CampaignContact.campaign_id == campaign_id,
                CallRecord.created_at >= datetime.now(UTC) - RATE_WINDOW,
            )
        )
    ).scalar()
    return int(count or 0)
