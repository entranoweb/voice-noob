"""Telephony API routes for Twilio and Telnyx integration.

This module provides:
- Webhook endpoints for inbound calls (Twilio/Telnyx)
- Phone number management (list, search, buy, release)
- Outbound call initiation
- Call status callbacks
- WebSocket endpoint for telephony media streaming
"""

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.settings import get_user_api_keys
from app.core.auth import CurrentUser, user_id_to_uuid
from app.core.call_ref import mint_call_ref, parse_call_ref
from app.core.config import settings
from app.core.limiter import limiter, require_rate_limit_store
from app.core.log_redaction import log_exception, redact_phone
from app.core.ownership import parse_uuid
from app.core.phone import E164Number
from app.core.public_url import public_base_url, public_ws_base_url
from app.core.stream_token import mint_stream_token
from app.core.webhook_replay import (
    DOCUMENT_TTL_SECONDS,
    EMPTY_DOCUMENT,
    ReplayClaim,
    answer_already_issued,
    claim_age_seconds,
    claim_answer_issued,
    mark_committed,
    release_claim_on_error,
    store_answer_document,
    stored_answer_document,
    twilio_long_ttl_seconds,
    webhook_is_duplicate,
)
from app.core.webhook_security import verify_telnyx_webhook, verify_twilio_webhook
from app.db.session import get_db
from app.models.agent import Agent
from app.models.call_record import CallDirection, CallRecord, CallStatus
from app.models.campaign import Campaign, CampaignContact, CampaignContactStatus

# Aliased: `PhoneNumber` in this module already means the provider DTO from
# services.telephony.base, which is a different thing from the table.
from app.models.phone_number import PhoneNumber as PhoneNumberRecord
from app.models.phone_number import PhoneNumberStatus
from app.models.privacy_settings import PrivacySettings
from app.models.workspace import AgentWorkspace
from app.monitoring.call_trace import TerminationReason
from app.monitoring.metrics import record_call_refused, record_redis_refusal
from app.services import outbound_limits
from app.services.call_admission import BUSY_DOCUMENT, DRAIN_DOCUMENT, webhook_at_capacity
from app.services.drain import is_draining
from app.services.qa import trigger_qa_evaluation
from app.services.telephony.telnyx_events import parse_telnyx_webhook
from app.services.telephony.telnyx_service import TelnyxConfigError, TelnyxService
from app.services.telephony.twilio_service import (
    TwilioService,
    TwilioTimeoutError,
)

if TYPE_CHECKING:
    from app.models.contact import Contact
    from app.services.telephony.base import PhoneNumber

router = APIRouter(prefix="/api/v1/telephony", tags=["telephony"])
webhook_router = APIRouter(prefix="/webhooks", tags=["webhooks"])

logger = structlog.get_logger()


# =============================================================================
# Pydantic Models
# =============================================================================


class PhoneNumberResponse(BaseModel):
    """Phone number response."""

    id: str
    phone_number: str
    friendly_name: str | None = None
    provider: str
    capabilities: dict[str, bool] | None = None
    assigned_agent_id: str | None = None
    webhook_configured: bool = True
    webhook_warning: str | None = None


class SearchPhoneNumbersRequest(BaseModel):
    """Request to search for phone numbers."""

    provider: str  # "twilio" or "telnyx"
    country: str = "US"
    area_code: str | None = None
    contains: str | None = None
    limit: int = 10


class PurchasePhoneNumberRequest(BaseModel):
    """Request to purchase a phone number."""

    provider: str  # "twilio" or "telnyx"
    phone_number: E164Number


class InitiateCallRequest(BaseModel):
    """Request to initiate an outbound call."""

    to_number: E164Number
    from_number: E164Number
    agent_id: str


class CallResponse(BaseModel):
    """Call response."""

    call_id: str
    call_control_id: str | None = None
    from_number: str
    to_number: str
    direction: str
    status: str
    agent_id: str | None = None


# =============================================================================
# Helper Functions
# =============================================================================


async def twilio_timeout_handler(_request: Request, exc: Exception) -> JSONResponse:
    """Tell the caller a Twilio request timed out, and whether it may still have happened."""
    assert isinstance(exc, TwilioTimeoutError)
    return JSONResponse(
        status_code=504,
        content={"detail": str(exc), "ambiguous": exc.ambiguous},
    )


async def get_twilio_service(
    user_id: int, db: AsyncSession, workspace_id: uuid.UUID | None = None
) -> TwilioService | None:
    """Get Twilio service for a user.

    Args:
        user_id: User ID (int)
        db: Database session
        workspace_id: Workspace UUID (required for workspace-specific API keys)
    """
    user_uuid = user_id_to_uuid(user_id)
    user_settings = await get_user_api_keys(user_uuid, db, workspace_id=workspace_id)

    if (
        not user_settings
        or not user_settings.twilio_account_sid
        or not user_settings.twilio_auth_token
    ):
        return None

    return TwilioService(
        account_sid=user_settings.twilio_account_sid,
        auth_token=user_settings.twilio_auth_token,
    )


async def twilio_auth_token_for_agent(agent: Agent | None, db: AsyncSession) -> str | None:
    """The Twilio auth token of the workspace that owns ``agent``, if it has one.

    This is what a Twilio webhook about that agent's number or call is verified
    against. The agent is always found from the webhook's target (the number it
    was sent to, the agent id in its path, the call record it reports on), never
    from the account the request says it comes from.
    """
    if agent is None:
        return None
    workspace_id = await get_agent_workspace_id(agent.id, db)
    if workspace_id is None:
        return None
    user_settings = await get_user_api_keys(
        user_id_to_uuid(agent.user_id), db, workspace_id=workspace_id
    )
    return (user_settings.twilio_auth_token or None) if user_settings else None


async def telnyx_public_key_for_agent(agent: Agent | None, db: AsyncSession) -> str | None:
    """The Telnyx public key of the workspace that owns ``agent``, if it has one.

    What a Telnyx webhook about that agent's number or call is verified against.
    As with Twilio, the agent comes from the webhook's target, never from what
    the request says about its sender.
    """
    if agent is None:
        return None
    workspace_id = await get_agent_workspace_id(agent.id, db)
    if workspace_id is None:
        return None
    user_settings = await get_user_api_keys(
        user_id_to_uuid(agent.user_id), db, workspace_id=workspace_id
    )
    return (user_settings.telnyx_public_key or None) if user_settings else None


async def _agent_by_id(agent_id: str | uuid.UUID | None, db: AsyncSession) -> Agent | None:
    try:
        agent_uuid = agent_id if isinstance(agent_id, uuid.UUID) else uuid.UUID(str(agent_id))
    except (ValueError, TypeError):
        return None
    result = await db.execute(select(Agent).where(Agent.id == agent_uuid))
    return result.scalar_one_or_none()


async def get_telnyx_service(
    user_id: int, db: AsyncSession, workspace_id: uuid.UUID | None = None
) -> TelnyxService | None:
    """Get Telnyx service for a user.

    Args:
        user_id: User ID (int)
        db: Database session
        workspace_id: Workspace UUID (required for workspace-specific API keys)
    """
    user_uuid = user_id_to_uuid(user_id)
    user_settings = await get_user_api_keys(user_uuid, db, workspace_id=workspace_id)

    if not user_settings or not user_settings.telnyx_api_key:
        return None

    return TelnyxService.from_user_settings(user_settings)


async def get_agent_by_phone_number(phone_number: str, db: AsyncSession) -> Agent | None:
    """Find the agent a call to this number should reach.

    Two places record that relationship and only one of them used to be read.

    ``Agent.phone_number_id`` is written by ``CreateAgentRequest`` and
    ``UpdateAgentRequest``; the agent create and edit pages send it.

    ``PhoneNumber.assigned_agent_id`` is written by
    ``PUT /api/v1/phone-numbers/{id}``; the phone-numbers page sends that, and
    it sets no column on the agent.

    Two screens offer the same choice and they write different tables. Only the
    first used to route, so a number assigned from the phone-numbers page left
    this lookup returning None, and the caller heard "no agent is configured for
    this number" while that page showed the agent assigned. Both are honoured
    now.

    Released and suspended numbers do not route: a number taken out of service
    should stop reaching an agent, and it is the assignment table that knows.
    """
    # Remove + prefix for comparison if present
    normalized = phone_number.lstrip("+")
    candidates = (phone_number, normalized, f"+{normalized}")

    # Who holds this number. The record table is the authority on ownership:
    # one live record per number is enforced by a unique index, and a number
    # that somehow has two owners reaches nobody rather than whichever row the
    # database returns first.
    records = (
        (
            await db.execute(
                select(PhoneNumberRecord).where(
                    PhoneNumberRecord.phone_number.in_(candidates),
                    PhoneNumberRecord.status != PhoneNumberStatus.RELEASED.value,
                )
            )
        )
        .scalars()
        .all()
    )
    record_owners = {record.user_id for record in records}
    if len(record_owners) > 1:
        logger.error("inbound_number_has_several_owners", owners=len(record_owners))
        return None

    # The agent's own free-text field. It is honoured only for the account that
    # holds the number: an agent in any other account that has written this
    # number into the field is ignored, so it can neither take the calls nor
    # break the owner's signature check. With no record at all (rows that
    # predate the table), it is honoured only when every agent claiming the
    # number belongs to one account.
    claimants = (
        (
            await db.execute(
                select(Agent)
                .where(Agent.phone_number_id.in_(candidates))
                .order_by(Agent.created_at, Agent.id)
            )
        )
        .scalars()
        .all()
    )
    if record_owners:
        owner = next(iter(record_owners))
        claimants = [agent for agent in claimants if user_id_to_uuid(agent.user_id) == owner]
    elif len({agent.user_id for agent in claimants}) > 1:
        logger.error("inbound_number_claimed_by_several_accounts")
        return None
    if claimants:
        return claimants[0]

    result = await db.execute(
        select(Agent)
        .join(PhoneNumberRecord, PhoneNumberRecord.assigned_agent_id == Agent.id)
        .where(
            PhoneNumberRecord.phone_number.in_(candidates),
            PhoneNumberRecord.status == PhoneNumberStatus.ACTIVE.value,
        )
        .limit(1)
    )
    agent = result.scalars().first()
    # An assignment is only as good as the agent's owner: a record must not
    # route to an agent in another account, however the row came to say so.
    if agent is not None and user_id_to_uuid(agent.user_id) not in record_owners:
        logger.error("inbound_number_assigned_across_accounts")
        return None
    return agent


async def get_agent_workspace_id(agent_id: uuid.UUID, db: AsyncSession) -> uuid.UUID | None:
    """Get the workspace ID for an agent.

    Args:
        agent_id: Agent UUID
        db: Database session

    Returns:
        Workspace UUID if agent belongs to a workspace, None otherwise
    """
    result = await db.execute(
        select(AgentWorkspace.workspace_id).where(AgentWorkspace.agent_id == agent_id).limit(1)
    )
    row = result.scalar_one_or_none()
    return row


def build_telnyx_stream_url(
    request: Request,
    agent_id: str | None,
    *,
    call_id: str = "",
    direction: str = "inbound",
) -> str:
    """The wss:// URL a Telnyx media stream should connect back to.

    The call identifier travels in the query string because the media stream and
    the webhook do not agree on one, and the direction travels with it because
    inbound and outbound calls share this endpoint — a trace that labels every
    outbound call inbound is worse than one with no direction at all.

    On the identifier: The webhook knows the call by the identifier
    Telnyx signed the request with; the stream announces a ``call_control_id`` in
    its start frame. On a TeXML application those are not guaranteed to be the
    same string, and the bridge needs to find the row the webhook created in
    order to attach a transcript to it. Passing it explicitly removes the guess.

    On the host: ``PUBLIC_URL`` wins when it is set, because it is already the
    source of truth for the webhook URLs registered against a purchased number
    (``configure_phone_number_webhook``) and the carrier has to reach both at the
    same host. ``request.base_url`` is derived from the request line and the Host
    header, so behind a proxy that does not forward them it resolves to the
    internal address the app is bound to — ``wss://internal:8000/...`` is handed
    to Telnyx, the stream never connects, and the caller hears silence while
    every log line reads healthy. The scheme is forced to ``wss`` either way; it
    is the host that goes wrong.

    On the token: the socket this URL points at admits nobody without one
    (``app.core.stream_token``). It is minted here, by the webhook that has
    just verified the carrier's signature, and is bound to this agent and to
    this ``call_id`` — so it cannot be carried to another agent's socket, nor
    presented beside a different call's identifier to reach that call's row.
    """
    ws_url = public_ws_base_url(request)
    token = mint_stream_token(provider="telnyx", agent_id=str(agent_id), call_id=call_id)
    query = f"direction={quote(direction, safe='')}&token={quote(token, safe='')}"
    if call_id:
        query = f"call_id={quote(call_id, safe='')}&{query}"
    return f"{ws_url}/ws/telephony/telnyx/{agent_id}?{query}"


def build_twilio_stream_url(request: Request, agent_id: str | None) -> str:
    """The wss:// URL a Twilio media stream should connect back to.

    Same host rule as the Telnyx builder, for the same reason. It carries no
    query string on purpose: Twilio drops query parameters from a ``<Stream>``
    URL and delivers custom values as ``<Parameter>`` elements in the start
    frame instead, so that is where this provider's stream token travels
    (``TwilioService.generate_answer_response``).
    """
    return f"{public_ws_base_url(request)}/ws/telephony/twilio/{agent_id}"


def build_answer_webhook_url(
    request: Request, provider: str, agent_id: str, call_ref: str | None = None
) -> str:
    """The URL a carrier fetches when an outbound call is answered.

    The carrier calls this from outside, so it needs the public host exactly
    as the stream URL does. Built from ``request.base_url`` it named the
    address the app is bound to whenever a proxy sat in front, and an
    outbound call was answered into nothing.
    """
    url = (
        f"{public_base_url(request)}/webhooks/{provider}/answer?agent_id={quote(agent_id, safe='')}"
    )
    if call_ref:
        url += f"&call_ref={quote(call_ref, safe='')}"
    return url


def build_status_callback_url(request: Request, provider: str, call_ref: str) -> str:
    """The URL the carrier posts call status events to for one outbound call."""
    return (
        f"{public_base_url(request)}/webhooks/{provider}/status?call_ref={quote(call_ref, safe='')}"
    )


async def _unbound_outbound_record(request: Request, db: AsyncSession) -> CallRecord | None:
    """The outbound row a ``call_ref`` names, if it still has no provider id."""
    record_id = parse_call_ref(request.query_params.get("call_ref"))
    if record_id is None:
        return None
    candidate = await db.get(CallRecord, record_id)
    if candidate is not None and candidate.provider_call_id is None:
        return candidate
    return None


async def _telnyx_record_for_event(
    request: Request, call_id: str, db: AsyncSession
) -> tuple[CallRecord | None, CallRecord | None]:
    """(record, unbound): the row a status event is about, read before the
    signature is checked.

    ``unbound`` is set when the row was found through ``call_ref`` because it
    has no provider id yet; the caller binds it once the event is verified. An
    empty ``call_id`` matches nothing: an event without a CallSid must not land
    on an unbound row (provider id NULL until the first webhook), whatever
    ``call_ref`` it carries.
    """
    if not call_id:
        return None, None
    found = (
        await db.execute(select(CallRecord).where(CallRecord.provider_call_id == call_id))
    ).scalar_one_or_none()
    if found is not None:
        return found, None
    unbound = await _unbound_outbound_record(request, db)
    return unbound, unbound


async def _bind_provider_call_id(
    request: Request, db: AsyncSession, provider_call_id: str, agent_id: uuid.UUID | None
) -> CallRecord | None:
    """Record the carrier's call id on the outbound row the ``call_ref`` names.

    Telnyx returns no call id when the call is dialled, so the row is written
    first with no ``provider_call_id`` (NULL) and the id arrives on the first
    webhook, as ``CallSid``. Call this only after the webhook's signature has
    been verified. The update matches only a row of this provider whose id is
    still NULL, so an id that is already set is never overwritten, and an empty
    ``CallSid`` is never written. ``agent_id`` is the agent the verified webhook
    belongs to; the row must be that agent's, so a ``call_ref`` leaked from
    another tenant cannot be bound by a webhook signed with this one's key.
    Returns the row, or None if there is no ``call_ref`` or it does not match
    an unbound row.
    """
    record_id = parse_call_ref(request.query_params.get("call_ref"))
    if record_id is None or not provider_call_id or agent_id is None:
        return None
    bound = await db.scalar(
        update(CallRecord)
        .where(
            CallRecord.id == record_id,
            CallRecord.provider == "telnyx",
            CallRecord.direction == CallDirection.OUTBOUND.value,
            CallRecord.provider_call_id.is_(None),
            CallRecord.agent_id == agent_id,
        )
        .values(provider_call_id=provider_call_id)
        .returning(CallRecord.id)
    )
    if bound is None:
        return None
    await db.commit()
    mark_committed(request)
    return await db.get(CallRecord, record_id)


async def update_campaign_contact_from_call(  # noqa: PLR0912
    call_record: CallRecord,
    call_status: str,
    duration_seconds: int,
    db: AsyncSession,
) -> None:
    """Update campaign contact status based on call outcome.

    Args:
        call_record: Call record that just completed
        call_status: Final call status (completed, busy, failed, no-answer, etc.)
        duration_seconds: Call duration in seconds
        db: Database session
    """
    # Only process outbound calls (campaigns make outbound calls)
    if call_record.direction != CallDirection.OUTBOUND.value:
        return

    # Find campaign contact that is currently being called to this number
    # from this campaign's agent (use selectinload to avoid N+1 queries)
    # A campaign call carries the contact it is an attempt for: use that, not a
    # guess from the number. Calls with no link (older rows) keep the old match.
    linked = call_record.campaign_contact_id is not None
    scope = (
        CampaignContact.id == call_record.campaign_contact_id
        if linked
        else Campaign.agent_id == call_record.agent_id
    )
    result = await db.execute(
        select(CampaignContact)
        .join(Campaign)
        .options(selectinload(CampaignContact.contact))
        .where(CampaignContact.status == CampaignContactStatus.CALLING.value, scope)
    )
    campaign_contacts = result.scalars().all()

    if not campaign_contacts:
        return

    # Find the matching campaign contact by phone number
    for cc in campaign_contacts:
        # Contact is already loaded via selectinload
        contact: Contact | None = cc.contact

        if not contact:
            continue

        # Check if phone numbers match (normalize both)
        contact_phone = contact.phone_number.lstrip("+").replace("-", "").replace(" ", "")
        to_phone = call_record.to_number.lstrip("+").replace("-", "").replace(" ", "")

        if not linked and contact_phone != to_phone:
            continue
        if linked and cc.last_attempt_at and call_record.created_at < cc.last_attempt_at:
            continue  # a late callback of an earlier attempt must not end this one

        # Found the matching campaign contact - update its status
        log = logger.bind(
            campaign_contact_id=str(cc.id),
            contact_id=contact.id,
            call_status=call_status,
        )

        # Map call status to campaign contact status
        status_map = {
            CallStatus.COMPLETED.value: CampaignContactStatus.COMPLETED.value,
            CallStatus.BUSY.value: CampaignContactStatus.BUSY.value,
            CallStatus.FAILED.value: CampaignContactStatus.FAILED.value,
            CallStatus.NO_ANSWER.value: CampaignContactStatus.NO_ANSWER.value,
            CallStatus.CANCELED.value: CampaignContactStatus.FAILED.value,
        }

        new_status = status_map.get(call_status, CampaignContactStatus.COMPLETED.value)

        campaign_result = await db.execute(select(Campaign).where(Campaign.id == cc.campaign_id))
        campaign = campaign_result.scalar_one_or_none()

        values: dict[str, Any] = {
            "status": new_status,
            "last_call_id": call_record.id,
            "last_call_duration_seconds": duration_seconds,
            "last_call_outcome": call_status,
        }
        failed = False
        if campaign and new_status in (
            CampaignContactStatus.FAILED.value,
            CampaignContactStatus.BUSY.value,
            CampaignContactStatus.NO_ANSWER.value,
        ):
            if cc.attempts < campaign.max_attempts_per_contact:
                from datetime import timedelta

                values["status"] = CampaignContactStatus.PENDING.value
                values["next_attempt_at"] = datetime.now(UTC) + timedelta(
                    minutes=campaign.retry_delay_minutes
                )
            else:
                failed = True

        # Only the writer that moves the contact out of CALLING counts it. The
        # sweeper may have ended it already; overwriting that, or counting it a
        # second time, would be wrong.
        moved = await db.execute(
            update(CampaignContact)
            .where(
                CampaignContact.id == cc.id,
                CampaignContact.status == CampaignContactStatus.CALLING.value,
            )
            .values(**values)
        )
        if not moved.rowcount:  # type: ignore[attr-defined]
            log.info("Campaign contact already ended; callback ignored")
            return
        if campaign:
            counters: dict[str, Any] = {
                "total_call_duration_seconds": Campaign.total_call_duration_seconds
                + duration_seconds
            }
            if new_status == CampaignContactStatus.COMPLETED.value:
                counters["contacts_completed"] = Campaign.contacts_completed + 1
            elif failed:
                counters["contacts_failed"] = Campaign.contacts_failed + 1
            await db.execute(update(Campaign).where(Campaign.id == campaign.id).values(**counters))
        if values["status"] == CampaignContactStatus.PENDING.value:
            log.info("Scheduling retry", next_attempt=values["next_attempt_at"].isoformat())

        log.info("Campaign contact updated", new_status=new_status)
        break  # Only update one campaign contact per call


# =============================================================================
# Phone Number Management Endpoints
# =============================================================================


@router.get("/phone-numbers", response_model=list[PhoneNumberResponse])
async def list_phone_numbers(
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    provider: str = Query("twilio", description="Provider: twilio or telnyx"),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> list[PhoneNumberResponse]:
    """List all phone numbers for the user's account.

    Args:
        provider: Telephony provider (twilio or telnyx)
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        List of phone numbers
    """
    log = logger.bind(user_id=current_user.id, provider=provider, workspace_id=workspace_id)
    log.info("listing_phone_numbers")

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    numbers: list[PhoneNumber] = []

    if provider == "twilio":
        twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
        if not twilio_service:
            # Return empty list when credentials not configured (not an error)
            return []
        numbers = await twilio_service.list_phone_numbers()

    elif provider == "telnyx":
        telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
        if not telnyx_service:
            # Return empty list when credentials not configured (not an error)
            return []
        numbers = await telnyx_service.list_phone_numbers()

    else:
        raise HTTPException(status_code=400, detail="Invalid provider. Use 'twilio' or 'telnyx'.")

    # Map to response model
    return [
        PhoneNumberResponse(
            id=n.id,
            phone_number=n.phone_number,
            friendly_name=n.friendly_name,
            provider=n.provider,
            capabilities=n.capabilities,
            assigned_agent_id=n.assigned_agent_id,
        )
        for n in numbers
    ]


@router.post("/phone-numbers/search", response_model=list[PhoneNumberResponse])
async def search_phone_numbers(
    request: SearchPhoneNumbersRequest,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> list[PhoneNumberResponse]:
    """Search for available phone numbers to purchase.

    Args:
        request: Search parameters
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        List of available phone numbers
    """
    log = logger.bind(user_id=current_user.id, provider=request.provider, workspace_id=workspace_id)
    log.info("searching_phone_numbers", country=request.country, area_code=request.area_code)

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    numbers: list[PhoneNumber] = []

    if request.provider == "twilio":
        twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
        if not twilio_service:
            raise HTTPException(
                status_code=400,
                detail="Twilio credentials not configured. Please add them in Settings.",
            )
        numbers = await twilio_service.search_phone_numbers(
            country=request.country,
            area_code=request.area_code,
            contains=request.contains,
            limit=request.limit,
        )

    elif request.provider == "telnyx":
        telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
        if not telnyx_service:
            raise HTTPException(
                status_code=400,
                detail="Telnyx credentials not configured. Please add them in Settings.",
            )
        numbers = await telnyx_service.search_phone_numbers(
            country=request.country,
            area_code=request.area_code,
            contains=request.contains,
            limit=request.limit,
        )

    else:
        raise HTTPException(status_code=400, detail="Invalid provider. Use 'twilio' or 'telnyx'.")

    return [
        PhoneNumberResponse(
            id=n.id,
            phone_number=n.phone_number,
            friendly_name=n.friendly_name,
            provider=n.provider,
            capabilities=n.capabilities,
        )
        for n in numbers
    ]


async def _configure_webhook_for_provider(
    service: TwilioService | TelnyxService,
    number_id: str,
    provider: str,
    log: structlog.stdlib.BoundLogger,
) -> bool:
    """Configure webhook for a purchased phone number.

    Returns False when configuring was attempted and did not succeed. It never
    raises for a Twilio timeout: the number is already bought, and failing the
    request would invite the user to buy a second one.
    """
    public_url = settings.PUBLIC_URL
    if not public_url:
        return True
    if not number_id:
        # Telnyx orders are asynchronous: the number's resource id may not exist
        # yet, and a webhook cannot be configured on a number we cannot address.
        log.warning("webhook_config_skipped_no_number_id", provider=provider)
        return False

    voice_url = f"{public_url}/webhooks/{provider}/voice"
    try:
        webhook_success = await service.configure_phone_number_webhook(
            phone_number_id=number_id,
            voice_url=voice_url,
        )
    except TwilioTimeoutError:
        log.warning("webhook_config_timed_out", provider=provider, phone_number_id=number_id)
        return False
    if webhook_success:
        log.info("webhook_configured", provider=provider, voice_url=voice_url)
    else:
        log.warning("webhook_config_failed", provider=provider, phone_number_id=number_id)
    return bool(webhook_success)


@router.post(
    "/phone-numbers/purchase",
    response_model=PhoneNumberResponse,
    dependencies=[Depends(require_rate_limit_store)],
)
@limiter.limit("5/minute")  # Strict rate limit for phone number purchases (costs money!)
async def purchase_phone_number(
    purchase_request: PurchasePhoneNumberRequest,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> PhoneNumberResponse:
    """Purchase a phone number.

    Args:
        purchase_request: Purchase request with provider and phone number
        request: HTTP request (for rate limiting)
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        Purchased phone number details
    """
    log = logger.bind(
        user_id=current_user.id, provider=purchase_request.provider, workspace_id=workspace_id
    )
    log.info("purchasing_phone_number", phone_number=redact_phone(purchase_request.phone_number))

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    number: PhoneNumber
    webhook_ok = True

    # Get public URL for webhook configuration
    if not settings.PUBLIC_URL:
        log.warning("PUBLIC_URL not configured, webhooks will not be set up automatically")

    if purchase_request.provider == "twilio":
        twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
        if not twilio_service:
            raise HTTPException(
                status_code=400,
                detail="Twilio credentials not configured. Please add them in Settings.",
            )
        number = await twilio_service.purchase_phone_number(purchase_request.phone_number)
        webhook_ok = await _configure_webhook_for_provider(twilio_service, number.id, "twilio", log)

    elif purchase_request.provider == "telnyx":
        telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
        if not telnyx_service:
            raise HTTPException(
                status_code=400,
                detail="Telnyx credentials not configured. Please add them in Settings.",
            )
        number = await telnyx_service.purchase_phone_number(purchase_request.phone_number)
        webhook_ok = await _configure_webhook_for_provider(telnyx_service, number.id, "telnyx", log)

    else:
        raise HTTPException(status_code=400, detail="Invalid provider. Use 'twilio' or 'telnyx'.")

    return PhoneNumberResponse(
        id=number.id,
        phone_number=number.phone_number,
        friendly_name=number.friendly_name,
        provider=number.provider,
        capabilities=number.capabilities,
        webhook_configured=webhook_ok,
        webhook_warning=None
        if webhook_ok
        else "The number was purchased, but its webhook could not be configured. "
        "Do not buy it again: configure the webhook for this number instead.",
    )


WEBHOOK_RETRY_WARNING = (
    "The webhook could not be configured. The carrier did not accept the change, "
    "or the server has no public URL. Try again, or set it in the carrier console."
)


@router.post("/phone-numbers/{phone_number_id}/webhook", response_model=PhoneNumberResponse)
@limiter.limit("10/minute")
async def reconfigure_phone_number_webhook(
    phone_number_id: str,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    provider: str = Query(..., description="Provider: twilio or telnyx"),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> PhoneNumberResponse:
    """Point an owned number's voice webhook at this server again.

    Runs the same configuration the purchase runs, so a number whose webhook
    failed at purchase can be repaired without buying it again. Idempotent: the
    carrier is told the same URL every time. ``webhook_configured`` is true only
    when the carrier accepted the change; a missing ``PUBLIC_URL`` is reported
    as not configured here, unlike at purchase where there is nothing to retry.
    """
    log = logger.bind(user_id=current_user.id, provider=provider, workspace_id=workspace_id)
    log.info("reconfiguring_phone_number_webhook", phone_number_id=phone_number_id)

    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    service: TwilioService | TelnyxService | None
    if provider == "twilio":
        service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
    elif provider == "telnyx":
        service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
    else:
        raise HTTPException(status_code=400, detail="Invalid provider. Use 'twilio' or 'telnyx'.")
    if not service:
        raise HTTPException(
            status_code=400,
            detail=f"{provider.title()} credentials not configured. Please add them in Settings.",
        )

    # Owned means: listed by the carrier under this workspace's own credentials.
    owned = {n.id: n for n in await service.list_phone_numbers()}
    number = owned.get(phone_number_id)
    if number is None:
        raise HTTPException(status_code=404, detail="Phone number not found")

    configured = bool(settings.PUBLIC_URL) and await _configure_webhook_for_provider(
        service, number.id, provider, log
    )
    return PhoneNumberResponse(
        id=number.id,
        phone_number=number.phone_number,
        friendly_name=number.friendly_name,
        provider=number.provider,
        capabilities=number.capabilities,
        assigned_agent_id=number.assigned_agent_id,
        webhook_configured=configured,
        webhook_warning=None if configured else WEBHOOK_RETRY_WARNING,
    )


@router.delete("/phone-numbers/{phone_number_id}")
async def release_phone_number(
    phone_number_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    provider: str = Query(..., description="Provider: twilio or telnyx"),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> dict[str, str]:
    """Release a phone number.

    Args:
        phone_number_id: Phone number ID to release
        provider: Telephony provider
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        Success message
    """
    log = logger.bind(user_id=current_user.id, provider=provider, workspace_id=workspace_id)
    log.info("releasing_phone_number", phone_number_id=phone_number_id)

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    success = False

    if provider == "twilio":
        twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
        if not twilio_service:
            raise HTTPException(
                status_code=400,
                detail="Twilio credentials not configured.",
            )
        success = await twilio_service.release_phone_number(phone_number_id)

    elif provider == "telnyx":
        telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
        if not telnyx_service:
            raise HTTPException(
                status_code=400,
                detail="Telnyx credentials not configured.",
            )
        success = await telnyx_service.release_phone_number(phone_number_id)

    else:
        raise HTTPException(status_code=400, detail="Invalid provider.")

    if not success:
        raise HTTPException(status_code=500, detail="Failed to release phone number.")

    return {"message": "Phone number released successfully"}


# =============================================================================
# Outbound Call Endpoints
# =============================================================================


async def _fail_record(db: AsyncSession, record: CallRecord) -> None:
    record.status = CallStatus.FAILED.value
    record.ended_at = datetime.now(UTC)
    await db.commit()


async def _reserve_workspace_line(db: AsyncSession, workspace_id: uuid.UUID) -> None:
    """Refuse (429) when the workspace has no outbound line free.

    Takes the workspace row lock, held until the caller commits the call record it
    is about to write, so concurrent dials (any worker, and the campaign dialer)
    cannot each see the same free line.
    """
    workspace = await outbound_limits.lock_workspace(db, workspace_id)
    free_lines = await outbound_limits.workspace_free_lines(db, workspace, workspace_id)
    if free_lines is not None and free_lines <= 0:
        await db.rollback()
        raise HTTPException(
            status_code=429,
            detail="This workspace has reached its limit of concurrent outbound calls. "
            "Try again when a call ends.",
        )


def _refuse_while_draining() -> None:
    """503 a new outbound call while this process drains for a restart."""
    if is_draining():
        raise HTTPException(
            status_code=503,
            detail="The service is restarting and not starting calls. Try again in a minute.",
            headers={"Retry-After": "60"},
        )


async def _require_dialable_agent(db: AsyncSession, agent_id: str, user_id: int) -> None:
    """404 for an agent the user does not own, 409 for one that is switched off.

    Runs before any provider lookup, line reservation or row, so a refused dial
    leaves nothing behind. An inactive agent would otherwise be dialled, and its
    answer would only be closed 4003: the person called hears silence.
    """
    result = await db.execute(
        select(Agent).where(
            Agent.id == parse_uuid(agent_id, "Agent"),
            Agent.user_id == user_id,  # Ensure user owns the agent
        )
    )
    agent = result.scalar_one_or_none()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.is_active:
        raise HTTPException(
            status_code=409, detail="This agent is inactive. Activate it before placing a call."
        )


@router.post(
    "/calls", response_model=CallResponse, dependencies=[Depends(require_rate_limit_store)]
)
@limiter.limit("30/minute")  # Rate limit outbound call initiation (costs money!)
async def initiate_call(
    call_request: InitiateCallRequest,
    request: Request,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> CallResponse:
    """Initiate an outbound call.

    Args:
        call_request: Call initiation request
        request: HTTP request (for rate limiting and building webhook URLs)
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        Call details
    """
    log = logger.bind(
        user_id=current_user.id, agent_id=call_request.agent_id, workspace_id=workspace_id
    )
    log.info(
        "initiating_call",
        to=redact_phone(call_request.to_number),
        from_=redact_phone(call_request.from_number),
    )

    _refuse_while_draining()

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    await _require_dialable_agent(db, call_request.agent_id, current_user.id)

    # Determine provider from agent's phone number configuration
    # Default to Telnyx if not specified
    provider = "telnyx"

    # Try Telnyx first
    telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
    twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)

    if not telnyx_service and not twilio_service:
        raise HTTPException(
            status_code=400,
            detail="No telephony provider configured. Please add Twilio or Telnyx credentials in Settings.",
        )

    agent_uuid = parse_uuid(call_request.agent_id, "Agent")

    await _reserve_workspace_line(db, workspace_uuid)
    call_record = CallRecord(
        user_id=user_id_to_uuid(current_user.id),
        workspace_id=workspace_uuid,
        provider="telnyx" if telnyx_service else "twilio",
        # Twilio's id is known once it dials; Telnyx never returns one, so its
        # row is written first with none and the first webhook fills it in.
        provider_call_id=None,
        agent_id=agent_uuid,
        direction=CallDirection.OUTBOUND.value,
        status=CallStatus.INITIATED.value,
        from_number=call_request.from_number,
        to_number=call_request.to_number,
    )

    if telnyx_service:
        provider = "telnyx"
        db.add(call_record)
        await db.commit()
        call_ref = mint_call_ref(call_record.id)
        try:
            # The carrier fetches these from outside, so they use the public host.
            call_info = await telnyx_service.initiate_call(
                to_number=call_request.to_number,
                from_number=call_request.from_number,
                webhook_url=build_answer_webhook_url(
                    request, "telnyx", call_request.agent_id, call_ref
                ),
                agent_id=call_request.agent_id,
                status_callback_url=build_status_callback_url(request, "telnyx", call_ref),
            )
        except Exception as e:
            # The row exists from the first commit: whatever went wrong, it must
            # not stay as a call in progress.
            await _fail_record(db, call_record)
            log.exception("outbound_dial_failed", error_type=type(e).__name__)
            if isinstance(e, TelnyxConfigError):
                raise HTTPException(status_code=400, detail=str(e)) from e
            if isinstance(e, httpx.HTTPError):
                raise HTTPException(
                    status_code=502, detail="Telnyx rejected the call request"
                ) from e
            raise
    elif twilio_service:
        provider = "twilio"
        # Reserved before dialling (as for Telnyx) so the cap counts this call.
        db.add(call_record)
        await db.commit()
        try:
            call_info = await twilio_service.initiate_call(
                to_number=call_request.to_number,
                from_number=call_request.from_number,
                webhook_url=build_answer_webhook_url(request, "twilio", call_request.agent_id),
                agent_id=call_request.agent_id,
            )
        except Exception:
            await _fail_record(db, call_record)
            raise
        call_record.provider_call_id = call_info.call_id
        await db.commit()
    else:
        raise HTTPException(status_code=500, detail="Failed to initialize telephony service")

    log.info("call_initiated", call_id=call_info.call_id or None, provider=provider)
    log.info("call_record_created", record_id=str(call_record.id))

    return CallResponse(
        # Telnyx gives no call id at dial time; ours stands in until it does.
        call_id=call_info.call_id or str(call_record.id),
        call_control_id=call_info.call_control_id,
        from_number=call_info.from_number,
        to_number=call_info.to_number,
        direction=call_info.direction.value,
        status=call_info.status.value,
        agent_id=call_info.agent_id,
    )


@router.post("/calls/{call_id}/hangup")
async def hangup_call(
    call_id: str,
    current_user: CurrentUser,
    db: AsyncSession = Depends(get_db),
    provider: str = Query(..., description="Provider: twilio or telnyx"),
    workspace_id: str = Query(..., description="Workspace ID for API key isolation"),
) -> dict[str, str]:
    """Hang up an active call.

    Args:
        call_id: Call ID to hang up
        provider: Telephony provider
        current_user: Authenticated user
        db: Database session
        workspace_id: Workspace ID for workspace-specific API keys

    Returns:
        Success message
    """
    log = logger.bind(
        user_id=current_user.id, call_id=call_id, provider=provider, workspace_id=workspace_id
    )
    log.info("hanging_up_call")

    # Parse workspace_id
    try:
        workspace_uuid = uuid.UUID(workspace_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail="Invalid workspace_id format") from e

    success = False

    if provider == "twilio":
        twilio_service = await get_twilio_service(current_user.id, db, workspace_id=workspace_uuid)
        if twilio_service:
            success = await twilio_service.hangup_call(call_id)

    elif provider == "telnyx":
        telnyx_service = await get_telnyx_service(current_user.id, db, workspace_id=workspace_uuid)
        if telnyx_service:
            success = await telnyx_service.hangup_call(call_id)

    if not success:
        raise HTTPException(status_code=500, detail="Failed to hang up call")

    return {"message": "Call ended successfully"}


# =============================================================================
# Twilio Webhook Endpoints
# =============================================================================


def _age_seconds(moment: datetime | None) -> float | None:
    if moment is None:
        return None
    if moment.tzinfo is None:  # SQLite hands back naive datetimes; the column is UTC
        moment = moment.replace(tzinfo=UTC)
    return (datetime.now(UTC) - moment).total_seconds()


async def _existing_call_age(
    provider: str, provider_call_id: str, db: AsyncSession
) -> float | None:
    """Seconds since an inbound call with this carrier id got its row; ``None``
    if it has none.

    A permanent, database-backed replay check for the inbound answering
    webhooks: unlike the Redis replay memory it does not expire and does not
    depend on Redis. A second answer for the same call would otherwise insert a
    second row and mint a second stream token. Uses
    ``ix_call_records_provider_call_id`` (non-unique). The age tells the caller
    whether the first answer may still be in flight (see ``_refuse_answer``).
    """
    if not provider_call_id:
        return None
    created = await db.scalar(
        select(CallRecord.created_at)
        .where(CallRecord.provider == provider, CallRecord.provider_call_id == provider_call_id)
        .limit(1)
    )
    return _age_seconds(created)


def _refuse_answer(age_seconds: float | None) -> Response:
    """No token for this answer: an empty document, or a retryable error.

    An empty ``<Response/>`` ends the call. That is right only once the first
    attempt has definitely finished and its stored document has expired
    (``age_seconds`` past ``DOCUMENT_TTL_SECONDS``). Inside that window, or when
    the age is unknown, this may be a genuine retry of an answer still in
    flight, or one whose document was never stored, so it gets 503 with
    ``Retry-After``: Telnyx retries 5xx, and for Twilio an error is the
    response its fallback URL and retry settings act on, where an empty
    document would certainly hang up.
    """
    if age_seconds is not None and age_seconds >= DOCUMENT_TTL_SECONDS:
        return Response(content=EMPTY_DOCUMENT, media_type="application/xml")
    return Response(
        content="answer in progress, retry",
        status_code=503,
        headers={"Retry-After": "1"},
        media_type="text/plain",
    )


# Matches PrivacySettings.data_retention_days default.
DEFAULT_RETENTION_DAYS = 365


async def _retention_days_for(agent: Agent, db: AsyncSession) -> int | None:
    days: int | None = await db.scalar(
        select(PrivacySettings.data_retention_days).where(PrivacySettings.user_id == agent.user_id)
    )
    return days


def _replay_ttl_for(agent: Agent | None, db: AsyncSession) -> Callable[[], Awaitable[int]]:
    """How long a Twilio inbound/answer replay key must be remembered, resolved
    lazily so it runs only AFTER the signature has verified (an unsigned request
    must not cost a database query).

    The call row is what stops a replay while it exists; the key has to cover
    the time after the row is gone. Rows go when the account's retention sweep
    (``PrivacySettings.data_retention_days``) or an erasure deletes them, so the
    key lives that period + 1 day. No settings row: the sweep never runs for the
    account, rows leave only by erasure, so the model default (365) is used.
    Owner unresolved, or the lookup failing (logged ``replay_ttl_lookup_failed``;
    its savepoint is unwound so the webhook can go on): the longest period an
    account may set.
    """

    async def resolve() -> int:
        if agent is None:
            return twilio_long_ttl_seconds(None)
        try:
            # A savepoint: a failed lookup unwinds only itself, and does not
            # expire the objects the webhook still holds (a full rollback would).
            async with db.begin_nested():
                days = await _retention_days_for(agent, db)
        except Exception as exc:
            logger.error("replay_ttl_lookup_failed", error=type(exc).__name__)  # noqa: TRY400
            return twilio_long_ttl_seconds(None)
        return twilio_long_ttl_seconds(days if days is not None else DEFAULT_RETENTION_DAYS)

    return resolve


_TERMINAL_STATUSES = frozenset(
    {
        CallStatus.COMPLETED.value,
        CallStatus.BUSY.value,
        CallStatus.FAILED.value,
        CallStatus.NO_ANSWER.value,
        CallStatus.CANCELED.value,
    }
)


# queued/initiated < ringing < in-progress < terminal. A callback that would
# move a call to an earlier rank (reordered, or replayed) is ignored.
_RANK = {
    CallStatus.INITIATED.value: 0,
    CallStatus.RINGING.value: 1,
    CallStatus.IN_PROGRESS.value: 2,
}


def _steps_backwards(current: str, new: str | None) -> bool:
    if new is None or current not in _RANK or new not in _RANK:
        return False
    return _RANK[new] < _RANK[current]


def _is_terminal(call_record: CallRecord) -> bool:
    return call_record.status in _TERMINAL_STATUSES or call_record.ended_at is not None


NO_AGENT_DOCUMENT = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Sorry, no agent is configured for this number. Goodbye.</Say>
    <Hangup/>
</Response>"""


async def _duplicate_answer(request: Request) -> Response:
    """An identical request inside the token lifetime gets the first document
    (a genuine retry whose first response was lost). With no stored document it
    is empty only once the first attempt is old enough to be done and expired;
    before that it is a retryable 503 (``_refuse_answer``)."""
    document = await stored_answer_document(request)
    if document:
        return Response(content=document, media_type="application/xml")
    return _refuse_answer(await claim_age_seconds(request))


async def _answer_response(request: Request, document: str) -> Response:
    await store_answer_document(request, document)
    return Response(content=document, media_type="application/xml")


async def _finish_call(
    db: AsyncSession, call_record: CallRecord, status: str, duration_seconds: int | None
) -> bool:
    """Move a call to a terminal state, once.

    One ``UPDATE ... WHERE ended_at IS NULL AND status NOT IN (terminal)``: only
    the callback that actually makes the transition gets a row back, so
    ``ended_at`` and the duration are written once and the caller fires the
    campaign and QA side effects only when this returns True. A replayed or
    reordered callback finds the call already finished and changes nothing.
    """
    now = datetime.now(UTC)
    if duration_seconds is None and call_record.answered_at is not None:
        duration_seconds = int((now - call_record.answered_at).total_seconds())
    values: dict[str, Any] = {"status": status, "ended_at": now}
    if duration_seconds is not None:
        values["duration_seconds"] = duration_seconds
    won = await db.scalar(
        update(CallRecord)
        .where(
            CallRecord.id == call_record.id,
            CallRecord.ended_at.is_(None),
            CallRecord.status.not_in(_TERMINAL_STATUSES),
        )
        .values(**values)
        .returning(CallRecord.id)
    )
    if won is None:
        return False
    await db.refresh(call_record)
    return True


# Held so the background QA task is not collected before it runs.
_qa_tasks: set[asyncio.Task[None]] = set()


async def finish_call_from_stream(
    db: AsyncSession,
    *,
    provider: str,
    provider_call_id: str,
    agent_id: uuid.UUID,
    failed: bool,
    duration_seconds: int,
) -> bool:
    """End a call's row because its media stream ended, if nothing else has.

    A carrier status callback is not guaranteed for every call (whether Telnyx
    posts one for an inbound TeXML call is undetermined), and without it the row
    stays ``ringing`` with a duration of 0 forever. The stream's end is the one
    thing this process always sees, so it closes the row when it is still open:
    ``completed``, or ``failed`` when our side ended the call.

    It goes through ``_finish_call``, so it is transition-only in both orders: a
    row a callback already ended is left alone, and a callback arriving later
    finds the row ended and is ignored (``_is_terminal``), so it can never move
    the status backwards. The campaign and QA side effects that a callback fires
    on the transition fire here instead, once. Scoped to the stream's own
    provider and agent, because the call identifier arrives from the connection.

    Returns whether this call made the transition.
    """
    result = await db.execute(
        select(CallRecord).where(
            CallRecord.provider == provider,
            CallRecord.provider_call_id == provider_call_id,
            CallRecord.agent_id == agent_id,
        )
    )
    call_record = result.scalar_one_or_none()
    if call_record is None or _is_terminal(call_record):
        return False
    status = CallStatus.FAILED.value if failed else CallStatus.COMPLETED.value
    if not await _finish_call(db, call_record, status, duration_seconds):
        return False
    await db.commit()
    call_id = call_record.id
    completed = call_record.status == CallStatus.COMPLETED.value
    # The row is already terminal, so nothing will run this again: a campaign
    # update that raises must not take the QA evaluation down with it, and must
    # not vanish. It is logged with the call's id and QA still runs.
    try:
        await update_campaign_contact_from_call(
            call_record=call_record,
            call_status=call_record.status,
            duration_seconds=call_record.duration_seconds or 0,
            db=db,
        )
        await db.commit()
    except Exception:
        log_exception(logger, "campaign_update_after_stream_end_failed", None, call_id=str(call_id))
        with contextlib.suppress(Exception):
            await db.rollback()
    if completed:
        task = asyncio.create_task(trigger_qa_evaluation(call_id), name="call_qa")
        _qa_tasks.add(task)
        task.add_done_callback(_qa_tasks.discard)
    return True


_NO_ROW: Any = object()


async def _lost_answer_age(provider: str, provider_call_id: str, db: AsyncSession) -> Any:
    """For an outbound row that exists but cannot be claimed: seconds since it
    was answered, a large number if it has ended, or ``_NO_ROW`` if there is
    no row."""
    row = (
        await db.execute(
            select(CallRecord.answered_at, CallRecord.ended_at, CallRecord.created_at).where(
                CallRecord.provider == provider,
                CallRecord.provider_call_id == provider_call_id,
            )
        )
    ).first()
    if row is None:
        return _NO_ROW
    answered_at, ended_at, created_at = row
    if ended_at is not None:
        return float("inf")
    return _age_seconds(answered_at or created_at)


_ROW_RECHECKS = 3
_ROW_RECHECK_DELAY_SECONDS = 0.2


async def _campaign_record_for(
    request: Request, provider: str, db: AsyncSession
) -> CallRecord | None:
    """The call record a campaign call was claimed under, named by the
    ``campaign_contact_id`` in the callback URL; ``None`` for any other call.

    Read-only: used to learn whose account should have signed the request.
    """
    raw = request.query_params.get("campaign_contact_id", "")
    try:
        cc_id = uuid.UUID(raw)
    except ValueError:
        return None
    found: CallRecord | None = (
        await db.execute(
            select(CallRecord)
            .where(
                CallRecord.provider == provider,
                CallRecord.campaign_contact_id == cc_id,
                CallRecord.direction == CallDirection.OUTBOUND.value,
            )
            .order_by(CallRecord.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    return found


async def _bind_campaign_record(
    request: Request,
    provider: str,
    provider_call_id: str,
    db: AsyncSession,
    agent_id: uuid.UUID | None,
) -> None:
    """Give the campaign call's record its carrier call id, from a verified webhook.

    The dialer writes the record before the carrier has named the call (and
    Telnyx's documented dial response carries no id at all), so the first
    webhook for the call is what ties the carrier's id to the record. Touches
    only the attempt's newest record that has no id yet; a call with no
    ``campaign_contact_id`` in its URL is not a campaign call and is left alone.
    The update is scoped to the agent whose account verified the webhook, so a
    URL naming another agent's contact binds nothing.
    """
    if not provider_call_id or agent_id is None:
        return
    raw = request.query_params.get("campaign_contact_id", "")
    try:
        cc_id = uuid.UUID(raw)
    except ValueError:
        return
    newest_unbound = (
        select(CallRecord.id)
        .where(
            CallRecord.provider == provider,
            CallRecord.agent_id == agent_id,
            CallRecord.campaign_contact_id == cc_id,
            CallRecord.provider_call_id.is_(None),
        )
        .order_by(CallRecord.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    result = await db.execute(
        update(CallRecord)
        .where(
            CallRecord.id == newest_unbound,
            CallRecord.agent_id == agent_id,
            CallRecord.provider_call_id.is_(None),
        )
        .values(provider_call_id=provider_call_id)
    )
    if result.rowcount:  # type: ignore[attr-defined]
        await db.commit()
        logger.info("campaign_call_record_bound", provider=provider, call_id=provider_call_id)


async def _claim_outbound_answer(
    request: Request, provider: str, provider_call_id: str, db: AsyncSession
) -> tuple[bool, float | None]:
    """Win the one-shot right to mint a stream token for an outbound call.

    The dial API writes the row (``answered_at`` NULL) *after* the carrier has
    been asked to dial; the answer webhook claims it with a single
    ``UPDATE ... WHERE answered_at IS NULL AND ended_at IS NULL RETURNING``.
    Exactly one concurrent answer gets a row back: permanent, independent of
    Redis, serialised by the database. Status callbacks never set ``answered_at``
    on an outbound call, so one that arrives first cannot make a legitimate
    answer lose.

    No row yet: the answer can beat the dial API's commit, so look again a few
    times. Still nothing: claim the call id in Redis with ``SET NX`` and the long
    replay TTL (and log it), and the row path refuses a call that key already
    covers, so the answer cannot be claimed twice by either route.
    """
    if await answer_already_issued(provider, provider_call_id):
        return False, None

    for attempt in range(_ROW_RECHECKS + 1):
        claimed = await db.scalar(
            update(CallRecord)
            .where(
                CallRecord.provider == provider,
                CallRecord.provider_call_id == provider_call_id,
                CallRecord.direction == CallDirection.OUTBOUND.value,
                CallRecord.answered_at.is_(None),
                CallRecord.ended_at.is_(None),
            )
            .values(answered_at=datetime.now(UTC))
            .returning(CallRecord.id)
        )
        if claimed is not None:
            await db.commit()
            mark_committed(request)
            return True, None
        lost_age = await _lost_answer_age(provider, provider_call_id, db)
        if lost_age is not _NO_ROW:
            return False, lost_age
        if attempt < _ROW_RECHECKS:
            await asyncio.sleep(_ROW_RECHECK_DELAY_SECONDS)

    logger.warning("outbound_answer_without_call_row", provider=provider, call_id=provider_call_id)
    claim = await claim_answer_issued(request, provider, provider_call_id)
    # Unreachable store: follows the replay guard (it logged): no token when closed.
    if claim is ReplayClaim.STORE_UNAVAILABLE and settings.webhook_replay_fail_closed:
        record_redis_refusal("webhook_replay")
        return False, None
    return claim is not ReplayClaim.DUPLICATE, None


INACTIVE_AGENT_DOCUMENT = """<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Say>Sorry, this call cannot be taken right now. Goodbye.</Say>
    <Hangup/>
</Response>"""


async def _refuse_inactive_outbound(
    request: Request, provider: str, provider_call_id: str, db: AsyncSession
) -> Response:
    """An outbound call answered after its agent was switched off: say goodbye,
    hang up, and end the row, which the stream door would otherwise leave
    ``ringing`` (it closes 4003). Ending is idempotent: a retry finds the row
    already ended and gets the same document."""
    call_record = (
        await db.scalar(
            select(CallRecord).where(
                CallRecord.provider == provider,
                CallRecord.provider_call_id == provider_call_id,
                CallRecord.direction == CallDirection.OUTBOUND.value,
            )
        )
        if provider_call_id
        else None
    )
    # Through _finish_call like every other terminal path: transition-only, and
    # the campaign contact leaves CALLING instead of waiting for the sweeper.
    if (
        call_record is not None
        and not _is_terminal(call_record)
        and await _finish_call(db, call_record, CallStatus.FAILED.value, None)
    ):
        call_record.termination_reason = TerminationReason.AGENT_INACTIVE.value
        await db.commit()
        mark_committed(request)
        await update_campaign_contact_from_call(
            call_record=call_record,
            call_status=call_record.status,
            duration_seconds=call_record.duration_seconds or 0,
            db=db,
        )
        await db.commit()
    logger.warning("outbound_answer_for_inactive_agent", provider=provider)
    return await _answer_response(request, INACTIVE_AGENT_DOCUMENT)


@webhook_router.post(
    "/twilio/voice", dependencies=[Depends(release_claim_on_error)], response_class=HTMLResponse
)
async def twilio_voice_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
    call_sid: str = Form(default="", alias="CallSid"),
    from_number: str = Form(default="", alias="From"),
    to_number: str = Form(default="", alias="To"),
    call_status: str = Form(default="", alias="CallStatus"),
) -> Response:
    """Handle incoming Twilio voice calls.

    This webhook is called when a call comes in to a Twilio phone number.
    It returns TwiML to connect the call to our WebSocket for AI handling.
    """
    # The number decides whose Twilio account should have signed this: the
    # workspace that owns the agent the number routes to. Looked up before the
    # signature is checked (a read, nothing is written) and then verified.
    agent = await get_agent_by_phone_number(to_number, db)
    await verify_twilio_webhook(
        request,
        await twilio_auth_token_for_agent(agent, db),
        replay_ttl=_replay_ttl_for(agent, db),
    )
    if webhook_is_duplicate(request):
        return await _duplicate_answer(request)

    log = logger.bind(
        webhook="twilio_voice",
        call_sid=call_sid,
        from_number=redact_phone(from_number),
        to_number=redact_phone(to_number),
        status=call_status,
    )
    log.info("twilio_incoming_call")

    agent_id = str(agent.id) if agent else None

    # An inactive agent is answered like no agent: its stream would only be
    # closed 4003, leaving the caller in silence and a row stuck in ringing.
    if not agent or not agent.is_active:
        log.warning("no_agent_for_number", to_number=redact_phone(to_number))
        # Return TwiML that says no agent is available
        return await _answer_response(request, NO_AGENT_DOCUMENT)

    existing_age = await _existing_call_age("twilio", call_sid, db)
    if existing_age is not None:
        log.warning("answer_webhook_for_existing_call", call_sid=call_sid)
        return _refuse_answer(existing_age)

    # Draining for a deploy: no new calls. Said and hung up before any row is
    # written, like the cap below.
    if is_draining():
        record_call_refused("twilio", "draining")
        log.warning("call_refused_draining", call_sid=call_sid)
        return await _answer_response(request, DRAIN_DOCUMENT)

    # At the cap: say so and hang up, before any row is written, so a refused
    # call never looks like a conversation.
    if await webhook_at_capacity():
        record_call_refused("twilio", "webhook")
        log.warning("call_refused_at_capacity", stage="webhook", call_sid=call_sid)
        return await _answer_response(request, BUSY_DOCUMENT)

    # Get workspace for the agent
    agent_workspace_id = await get_agent_workspace_id(agent.id, db)

    # Create call record for inbound call
    call_record = CallRecord(
        # call_records keys its owner by UUID while Agent carries the integer
        # user id. Passing the integer straight through raises on insert against
        # Postgres, so no inbound call has ever landed a row.
        user_id=user_id_to_uuid(agent.user_id),
        workspace_id=agent_workspace_id,
        provider="twilio",
        provider_call_id=call_sid,
        agent_id=agent.id,
        direction=CallDirection.INBOUND.value,
        status=CallStatus.RINGING.value,
        from_number=from_number,
        to_number=to_number,
    )
    db.add(call_record)
    await db.commit()
    mark_committed(request)
    log.info("call_record_created", record_id=str(call_record.id))

    # Build WebSocket URL for media streaming, and the token that admits this
    # call's stream to this agent. Bound to the CallSid Twilio signed, which is
    # the callSid its start frame will announce.
    stream_url = build_twilio_stream_url(request, agent_id)
    stream_token = mint_stream_token(provider="twilio", agent_id=str(agent_id), call_id=call_sid)

    # Generate TwiML to connect to our WebSocket
    twilio_service = TwilioService("", "")  # Just need TwiML generation
    twiml = twilio_service.generate_answer_response(stream_url, agent_id, stream_token=stream_token)

    log.info("twilio_twiml_generated", agent_id=agent_id)

    return await _answer_response(request, twiml)


@webhook_router.post("/twilio/status", dependencies=[Depends(release_claim_on_error)])
async def twilio_status_callback(  # noqa: PLR0912
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    call_sid: str = Form(default="", alias="CallSid"),
    call_status: str = Form(default="", alias="CallStatus"),
    call_duration: str = Form(default="0", alias="CallDuration"),
    from_number: str = Form(default="", alias="From"),
    to_number: str = Form(default="", alias="To"),
) -> dict[str, str]:
    """Handle Twilio call status callbacks.

    Called when call status changes (initiated, ringing, answered, completed).
    """
    # Find the call record first: the call it reports on decides whose Twilio
    # account should have signed this. Nothing is changed until that is verified.
    # A callback with no CallSid reports on nothing. Looking up "" would match
    # the empty ids older outbound rows may hold (or several of them, a 500).
    if not call_sid:
        await verify_twilio_webhook(request, await twilio_auth_token_for_agent(None, db))
        return {"status": "ignored"}
    result = await db.execute(select(CallRecord).where(CallRecord.provider_call_id == call_sid))
    call_record = result.scalars().first()
    owner_record = call_record or await _campaign_record_for(request, "twilio", db)
    owner = await _agent_by_id(owner_record.agent_id, db) if owner_record else None
    await verify_twilio_webhook(request, await twilio_auth_token_for_agent(owner, db))
    if webhook_is_duplicate(request):
        return {"status": "duplicate"}
    if call_record is None and owner_record is not None:
        # A campaign call whose first webhook is this one (no answer to speak of).
        await _bind_campaign_record(request, "twilio", call_sid, db, owner_record.agent_id)
        result = await db.execute(select(CallRecord).where(CallRecord.provider_call_id == call_sid))
        call_record = result.scalar_one_or_none()

    log = logger.bind(
        webhook="twilio_status",
        call_sid=call_sid,
        status=call_status,
        duration=call_duration,
    )
    log.info("twilio_status_update")

    if call_record:
        # Map Twilio status to our status
        status_map = {
            "initiated": CallStatus.INITIATED.value,
            "ringing": CallStatus.RINGING.value,
            "in-progress": CallStatus.IN_PROGRESS.value,
            "completed": CallStatus.COMPLETED.value,
            "busy": CallStatus.BUSY.value,
            "failed": CallStatus.FAILED.value,
            "no-answer": CallStatus.NO_ANSWER.value,
            "canceled": CallStatus.CANCELED.value,
        }

        new_status = status_map.get(call_status, call_status)
        if _is_terminal(call_record):
            # Transition-only: a call that has ended is never changed again. A
            # signed callback that arrives after (reordered, or a captured one
            # replayed under any key) cannot reopen it, rewrite ended_at or the
            # duration, or fire the campaign and QA side effects a second time.
            log.warning(
                "twilio_status_after_terminal_ignored",
                recorded=call_record.status,
                received=call_status,
            )
            return {"status": "ignored"}

        if new_status in _TERMINAL_STATUSES:
            duration = int(call_duration) if call_duration else None
            if await _finish_call(db, call_record, new_status, duration):
                await db.commit()
                mark_committed(request)
                await update_campaign_contact_from_call(
                    call_record=call_record,
                    call_status=call_record.status,
                    duration_seconds=call_record.duration_seconds or 0,
                    db=db,
                )
                if call_record.status == CallStatus.COMPLETED.value:
                    background_tasks.add_task(trigger_qa_evaluation, call_record.id)
                    log.info("qa_evaluation_triggered", call_id=str(call_record.id))
            else:
                log.warning("twilio_status_lost_race_ignored", received=call_status)
                return {"status": "ignored"}
        else:
            if _steps_backwards(call_record.status, new_status):
                log.warning(
                    "twilio_status_backwards_ignored",
                    recorded=call_record.status,
                    received=call_status,
                )
                return {"status": "ignored"}
            call_record.status = new_status
            if (
                call_status == "in-progress"
                and not call_record.answered_at
                and call_record.direction != CallDirection.OUTBOUND.value
            ):
                # Outbound calls: the answer webhook owns answered_at (it is the
                # one-shot claim on minting the stream token).
                call_record.answered_at = datetime.now(UTC)

        await db.commit()
        log.info("call_record_updated", record_id=str(call_record.id), status=call_status)
    else:
        log.warning("call_record_not_found", call_sid=call_sid)

    return {"status": "received"}


@webhook_router.post(
    "/twilio/answer", dependencies=[Depends(release_claim_on_error)], response_class=HTMLResponse
)
async def twilio_answer_webhook(
    request: Request,
    agent_id: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Handle Twilio outbound call connection.

    Called when an outbound call is answered by the recipient.
    Returns TwiML to connect to our WebSocket.
    """
    # The agent named in the path decides whose Twilio account should have
    # signed this.
    owner = await _agent_by_id(agent_id, db)
    await verify_twilio_webhook(
        request,
        await twilio_auth_token_for_agent(owner, db),
        replay_ttl=_replay_ttl_for(owner, db),
    )
    if webhook_is_duplicate(request):
        return await _duplicate_answer(request)

    # Twilio posts the CallSid with the answer request; the stream's start
    # frame announces the same one, and the token is bound to it.
    form = await request.form()
    call_sid = str(form.get("CallSid", ""))

    log = logger.bind(webhook="twilio_answer", agent_id=agent_id, call_sid=call_sid)
    await _bind_campaign_record(request, "twilio", call_sid, db, owner.id if owner else None)
    if owner is not None and not owner.is_active:
        return await _refuse_inactive_outbound(request, "twilio", call_sid, db)
    won, lost_age = await _claim_outbound_answer(request, "twilio", call_sid, db)
    if not won:
        log.warning("outbound_answer_already_claimed")
        return _refuse_answer(lost_age)
    log.info("twilio_outbound_answered")

    stream_url = build_twilio_stream_url(request, agent_id)
    stream_token = mint_stream_token(provider="twilio", agent_id=agent_id, call_id=call_sid)

    twilio_service = TwilioService("", "")
    twiml = twilio_service.generate_answer_response(stream_url, agent_id, stream_token=stream_token)

    return await _answer_response(request, twiml)


# =============================================================================
# Telnyx Webhook Endpoints
# =============================================================================


@webhook_router.post(
    "/telnyx/voice", dependencies=[Depends(release_claim_on_error)], response_class=HTMLResponse
)
async def telnyx_voice_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Handle incoming Telnyx voice calls.

    This webhook is called when a call comes in to a Telnyx phone number.
    It returns TeXML to connect the call to our WebSocket for AI handling.
    """
    # Accepts both the TeXML (form-encoded) and Call Control (JSON) shapes. A
    # number attached to a TeXML application — which is what the purchase flow
    # configures, and the only mode in which returning a document does anything —
    # posts the form-encoded one.
    #
    # Read before it is verified, and only to learn which number it is for: the
    # number decides whose Telnyx account should have signed it. Nothing is
    # logged, stored or answered from it until the signature has been checked.
    event = await parse_telnyx_webhook(request)
    agent = await get_agent_by_phone_number(event.to_number, db)
    await verify_telnyx_webhook(request, await telnyx_public_key_for_agent(agent, db))
    if webhook_is_duplicate(request):
        return await _duplicate_answer(request)

    log = logger.bind(
        webhook="telnyx_voice",
        call_control_id=event.call_id,
        from_number=redact_phone(event.from_number),
        to_number=redact_phone(event.to_number),
        event_type=event.event_type,
        wire_format=event.wire_format.value,
    )
    log.info("telnyx_incoming_call")

    agent_id = str(agent.id) if agent else None

    # An inactive agent is answered like no agent (see twilio_voice_webhook).
    if not agent or not agent.is_active:
        log.warning("no_agent_for_number", to_number=redact_phone(event.to_number))
        return await _answer_response(request, NO_AGENT_DOCUMENT)

    existing_age = await _existing_call_age("telnyx", event.call_id, db)
    if existing_age is not None:
        log.warning("answer_webhook_for_existing_call", call_control_id=event.call_id)
        return _refuse_answer(existing_age)

    # Draining for a deploy: no new calls. Said and hung up before any row is
    # written, like the cap below.
    if is_draining():
        record_call_refused("telnyx", "draining")
        log.warning("call_refused_draining", call_control_id=event.call_id)
        return await _answer_response(request, DRAIN_DOCUMENT)

    # At the cap: say so and hang up, before any row is written, so a refused
    # call never looks like a conversation.
    if await webhook_at_capacity():
        record_call_refused("telnyx", "webhook")
        log.warning("call_refused_at_capacity", stage="webhook", call_control_id=event.call_id)
        return await _answer_response(request, BUSY_DOCUMENT)

    # Get workspace for the agent
    agent_workspace_id = await get_agent_workspace_id(agent.id, db)

    # Create call record for inbound call
    call_record = CallRecord(
        # call_records keys its owner by UUID while Agent carries the integer
        # user id. Passing the integer straight through raises on insert against
        # Postgres, so no inbound call has ever landed a row.
        user_id=user_id_to_uuid(agent.user_id),
        workspace_id=agent_workspace_id,
        provider="telnyx",
        provider_call_id=event.call_id,
        agent_id=agent.id,
        direction=CallDirection.INBOUND.value,
        status=CallStatus.RINGING.value,
        from_number=event.from_number,
        to_number=event.to_number,
    )
    db.add(call_record)
    await db.commit()
    mark_committed(request)
    log.info("call_record_created", record_id=str(call_record.id))

    stream_url = build_telnyx_stream_url(request, agent_id, call_id=event.call_id)

    telnyx_service = TelnyxService("")
    texml = telnyx_service.generate_answer_response(stream_url, agent_id)

    log.info("telnyx_texml_generated", agent_id=agent_id)

    return await _answer_response(request, texml)


@webhook_router.post(
    "/telnyx/answer", dependencies=[Depends(release_claim_on_error)], response_class=HTMLResponse
)
async def telnyx_answer_webhook(
    request: Request,
    agent_id: str = Query(default=""),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Handle Telnyx outbound call connection.

    Called when an outbound call is answered by the recipient.
    Returns TeXML to connect to our WebSocket.
    """
    # The agent named in the path decides whose Telnyx account should have
    # signed this.
    owner = await _agent_by_id(agent_id, db)
    await verify_telnyx_webhook(request, await telnyx_public_key_for_agent(owner, db))
    if webhook_is_duplicate(request):
        return await _duplicate_answer(request)

    event = await parse_telnyx_webhook(request)
    # First webhook of an outbound call: learn the carrier's id for our row.
    await _bind_provider_call_id(request, db, event.call_id, owner.id if owner else None)

    log = logger.bind(
        webhook="telnyx_answer",
        agent_id=agent_id,
        call_control_id=event.call_id,
        wire_format=event.wire_format.value,
    )
    if owner is not None and not owner.is_active:
        return await _refuse_inactive_outbound(request, "telnyx", event.call_id, db)
    won, lost_age = await _claim_outbound_answer(request, "telnyx", event.call_id, db)
    if not won:
        log.warning("outbound_answer_already_claimed")
        return _refuse_answer(lost_age)
    log.info("telnyx_outbound_answered")

    stream_url = build_telnyx_stream_url(
        request, agent_id, call_id=event.call_id, direction="outbound"
    )

    telnyx_service = TelnyxService("")
    texml = telnyx_service.generate_answer_response(stream_url, agent_id)

    return await _answer_response(request, texml)


@webhook_router.post("/telnyx/status", dependencies=[Depends(release_claim_on_error)])
async def telnyx_status_callback(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Handle Telnyx call status callbacks.

    Called when call events occur (call.initiated, call.answered, call.hangup, etc).
    """
    # Find the call record first: the call it reports on decides whose Telnyx
    # account should have signed this. Nothing is changed until that is verified.
    event = await parse_telnyx_webhook(request)
    call_record, unbound = await _telnyx_record_for_event(request, event.call_id, db)
    owner = await _agent_by_id(call_record.agent_id, db) if call_record else None
    await verify_telnyx_webhook(request, await telnyx_public_key_for_agent(owner, db))
    if webhook_is_duplicate(request):
        return {"status": "duplicate"}
    bound = (
        await _bind_provider_call_id(request, db, event.call_id, unbound.agent_id)
        if unbound
        else None
    )
    call_record = bound or call_record

    log = logger.bind(
        webhook="telnyx_status",
        event_type=event.event_type,
        call_control_id=event.call_id,
        wire_format=event.wire_format.value,
    )
    log.info("telnyx_status_update")

    if call_record:
        new_status = event.resolved_status()
        if _is_terminal(call_record):
            # Transition-only, as for Twilio: an ended call is never changed.
            log.warning(
                "telnyx_event_after_terminal_ignored",
                recorded=call_record.status,
                received=event.event_type,
            )
            return {"status": "ignored"}

        if event.is_hangup:
            # Prefer the carrier's own figure; fall back to our timestamps. The
            # carrier bills on its number, and a call answered before this
            # process restarted has no answered_at to subtract from.
            final = new_status.value if new_status is not None else call_record.status
            if await _finish_call(db, call_record, final, event.duration_seconds):
                await db.commit()
                mark_committed(request)
                await update_campaign_contact_from_call(
                    call_record=call_record,
                    call_status=call_record.status,
                    duration_seconds=call_record.duration_seconds or 0,
                    db=db,
                )
                if call_record.status == CallStatus.COMPLETED.value:
                    background_tasks.add_task(trigger_qa_evaluation, call_record.id)
                    log.info("qa_evaluation_triggered", call_id=str(call_record.id))
            else:
                return {"status": "ignored"}
        else:
            if _steps_backwards(call_record.status, new_status.value if new_status else None):
                log.warning(
                    "telnyx_event_backwards_ignored",
                    recorded=call_record.status,
                    received=event.event_type,
                )
                return {"status": "ignored"}
            if new_status is not None:
                call_record.status = new_status.value
            if (
                event.is_answered
                and not call_record.answered_at
                and call_record.direction != CallDirection.OUTBOUND.value
            ):
                # Outbound calls: the answer webhook owns answered_at (it is the
                # one-shot claim on minting the stream token).
                call_record.answered_at = datetime.now(UTC)

        await db.commit()
        # Not `event=`: structlog reserves that key for the message itself, and
        # passing it raises inside the logger.
        log.info(
            "call_record_updated",
            record_id=str(call_record.id),
            telnyx_event=event.event_type,
        )
    else:
        log.warning("call_record_not_found", call_control_id=event.call_id)

    return {"status": "received"}
