"""Campaign worker service for processing outbound calling campaigns.

This background worker:
1. Polls for running campaigns
2. Checks calling hours and concurrent call limits
3. Gets pending contacts and initiates outbound calls
4. Updates campaign contact status based on call outcomes
"""

import asyncio
import contextlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import pytz  # type: ignore[import-untyped]
import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.settings import get_user_api_keys
from app.core.call_ref import mint_call_ref
from app.core.config import settings
from app.core.log_redaction import log_exception, redact_phone
from app.db.session import AsyncSessionLocal
from app.models.agent import Agent
from app.models.call_record import CallDirection, CallRecord, CallStatus
from app.models.campaign import (
    Campaign,
    CampaignContact,
    CampaignContactStatus,
    CampaignStatus,
)
from app.monitoring.metrics import (
    record_campaign_terminal_status_missing,
    record_redis_refusal,
)
from app.services import call_admission, call_registry, outbound_limits
from app.services.drain import is_draining
from app.services.telephony.telnyx_service import TelnyxConfigError, TelnyxService
from app.services.telephony.twilio_service import TwilioService, is_ambiguous_send_failure

logger = structlog.get_logger()

# Worker configuration
POLL_INTERVAL_SECONDS = 5  # How often to check for work
MAX_CALLS_PER_TICK = 10  # Maximum calls to initiate per poll cycle
# A contact CALLING this long with no live call record is stuck, not talking.
STALE_CALLING_AFTER = timedelta(minutes=60)
# A call record still initiated/ringing this long after it was made is not on a line.
# A call the carrier has reported on that still has no terminal status this long
# after the bridge's own duration cap (CALL_MAX_DURATION_S) lost its callback.
LOST_CALLBACK_MARGIN = timedelta(minutes=10)
# A record that ended this long ago with its contact still CALLING lost the
# update that follows it; the grace keeps the sweep off the normal path.
LOST_CALLBACK_GRACE = timedelta(minutes=5)
_OPEN_STATUSES = (CallStatus.INITIATED, CallStatus.RINGING, CallStatus.IN_PROGRESS)
RINGING_WINDOW = timedelta(minutes=10)


@dataclass(frozen=True)
class _Claim:
    """A contact committed as CALLING, as plain values (safe across a rollback)."""

    campaign_contact_id: uuid.UUID
    contact_id: int
    phone_number: str
    attempts: int  # including this one
    record_id: uuid.UUID  # the call record written in the same transaction


class CampaignWorker:
    """Background worker for processing campaign outbound calls."""

    def __init__(self, base_url: str = "http://localhost:8000"):
        """Initialize the campaign worker.

        Args:
            base_url: Base URL for webhook callbacks (e.g., ngrok URL for development)
        """
        self.base_url = base_url.rstrip("/")
        self.running = False
        self.logger = logger.bind(component="campaign_worker")
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the campaign worker background task."""
        if self.running:
            self.logger.warning("Campaign worker already running")
            return

        self.running = True
        self._task = asyncio.create_task(self._run_loop())
        self.logger.info("Campaign worker started", base_url=self.base_url)

    async def stop(self) -> None:
        """Stop the campaign worker."""
        self.running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        self.logger.info("Campaign worker stopped")

    async def _run_loop(self) -> None:
        """Main worker loop that polls for campaigns to process."""
        while self.running:
            try:
                await self._process_campaigns()
            except Exception:
                log_exception(self.logger, "Error in campaign worker loop", None)

            await asyncio.sleep(POLL_INTERVAL_SECONDS)

    async def _process_campaigns(self) -> None:
        """Sweep stale contacts, then process every running campaign."""
        if is_draining():
            return  # no new calls while the deploy drain runs; the sweep can wait
        try:
            async with AsyncSessionLocal() as db:
                await self._sweep_stale_calling(db)
        except Exception:
            log_exception(self.logger, "Error sweeping stale calling contacts", None)

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(Campaign.id).where(Campaign.status == CampaignStatus.RUNNING.value)
            )
            campaign_ids = list(result.scalars().all())

        if not campaign_ids:
            return

        self.logger.debug("Processing campaigns", count=len(campaign_ids))

        # One session per campaign: a rollback after one campaign's failure must
        # not expire the objects of the next.
        for campaign_id in campaign_ids:
            try:
                async with AsyncSessionLocal() as db:
                    loaded = await db.execute(
                        select(Campaign)
                        .options(selectinload(Campaign.agent))
                        .where(Campaign.id == campaign_id)
                    )
                    campaign = loaded.scalar_one_or_none()
                    if campaign is not None and campaign.status == CampaignStatus.RUNNING.value:
                        await self._process_campaign(campaign, db)
            except Exception:
                log_exception(
                    self.logger,
                    "Error processing campaign",
                    None,
                    campaign_id=str(campaign_id),
                )

    async def _sweep_stale_calling(self, db: AsyncSession) -> int:
        """Release contacts stuck in CALLING (a crash, a lost status webhook).

        A contact is stale when it has been CALLING for ``STALE_CALLING_AFTER``
        and no live call record carries its carrier call id. It goes back to
        PENDING with the retry delay while attempts remain; at the limit it is
        FAILED. Every claim spends an attempt, so this cannot loop forever.
        """
        now = datetime.now(UTC)
        # Only a contact whose attempt never heard from the carrier is stuck. Once
        # any webhook has named the call (its record carries a provider id), the
        # call's own callbacks own the contact's state, however long it runs.
        carrier_heard = (
            select(CallRecord.id)
            .where(
                CallRecord.campaign_contact_id == CampaignContact.id,
                CallRecord.provider_call_id.is_not(None),
                CallRecord.created_at >= CampaignContact.last_attempt_at,
            )
            .exists()
        )
        result = await db.execute(
            select(CampaignContact, Campaign)
            .join(Campaign, Campaign.id == CampaignContact.campaign_id)
            .where(
                CampaignContact.status == CampaignContactStatus.CALLING.value,
                func.coalesce(CampaignContact.last_attempt_at, CampaignContact.updated_at)
                < now - STALE_CALLING_AFTER,
                ~carrier_heard,
            )
            .with_for_update(of=CampaignContact, skip_locked=True)
        )
        swept = 0
        for cc, campaign in result.all():
            if cc.attempts < campaign.max_attempts_per_contact:
                cc.status = CampaignContactStatus.PENDING.value
                cc.next_attempt_at = now + timedelta(minutes=campaign.retry_delay_minutes)
                cc.last_call_outcome = "stale_calling_reset"
            else:
                cc.status = CampaignContactStatus.FAILED.value
                cc.last_call_outcome = "stale_calling_exhausted"
                await db.execute(
                    update(Campaign)
                    .where(Campaign.id == campaign.id)
                    .values(contacts_failed=Campaign.contacts_failed + 1)
                )
            await self._close_unbound_records(db, cc.id)
            swept += 1
        lost = await self._close_lost_callbacks(db, now)
        await db.commit()
        if swept:
            self.logger.warning("Released stale calling contacts", count=swept)
        return swept + lost

    async def _close_lost_callbacks(self, db: AsyncSession, now: datetime) -> int:
        """End contacts the carrier reported on whose own callbacks never finished them.

        A contact still CALLING with a bound call record is normally finished by
        the call's terminal callback. When that never lands (the callback is
        lost, or the process dies between ending the record and updating the
        contact), the contact would hold a concurrency slot for good. Two cases,
        both closed here and never retried (it may have been a whole
        conversation):

        - the record is already terminal and has been for ``LOST_CALLBACK_GRACE``:
          the contact follows the record (COMPLETED if it completed, otherwise
          FAILED ``terminal_status_missing``);
        - the record is still open after ``CALL_MAX_DURATION_S`` plus
          ``LOST_CALLBACK_MARGIN``: no call can still be running, so the record is
          closed with an unknown termination reason and the contact is FAILED
          ``terminal_status_missing``.

        The contact update is conditional on it still being CALLING, so a
        concurrent terminal callback and this sweep count it exactly once.
        """
        limit = timedelta(seconds=settings.CALL_MAX_DURATION_S) + LOST_CALLBACK_MARGIN
        terminal = [s.value for s in CallStatus if s not in _OPEN_STATUSES]
        record_over = and_(
            CallRecord.ended_at.is_not(None),
            CallRecord.ended_at < now - LOST_CALLBACK_GRACE,
        )
        result = await db.execute(
            select(CampaignContact, CallRecord)
            .join(CallRecord, CallRecord.campaign_contact_id == CampaignContact.id)
            .where(
                CampaignContact.status == CampaignContactStatus.CALLING.value,
                CallRecord.provider_call_id.is_not(None),
                CallRecord.created_at >= CampaignContact.last_attempt_at,
                or_(CampaignContact.last_attempt_at < now - limit, record_over),
            )
            .order_by(CallRecord.created_at.desc())
            .with_for_update(of=CampaignContact, skip_locked=True)
        )
        newest: dict[uuid.UUID, tuple[CampaignContact, CallRecord]] = {}
        for cc, record in result.all():
            newest.setdefault(cc.id, (cc, record))

        closed = 0
        for cc, record in newest.values():
            completed = record.status == CallStatus.COMPLETED.value
            if record.ended_at is None and record.status not in terminal:
                await db.execute(
                    update(CallRecord)
                    .where(CallRecord.id == record.id, CallRecord.ended_at.is_(None))
                    .values(
                        status=CallStatus.FAILED.value,
                        ended_at=now,
                        termination_reason=func.coalesce(CallRecord.termination_reason, "unknown"),
                    )
                )
                completed = False
            outcome = "completed" if completed else "terminal_status_missing"
            moved = await db.execute(
                update(CampaignContact)
                .where(
                    CampaignContact.id == cc.id,
                    CampaignContact.status == CampaignContactStatus.CALLING.value,
                )
                .values(
                    status=(
                        CampaignContactStatus.COMPLETED.value
                        if completed
                        else CampaignContactStatus.FAILED.value
                    ),
                    last_call_outcome=outcome,
                    last_call_id=record.id,
                    last_call_duration_seconds=record.duration_seconds or 0,
                )
            )
            if not moved.rowcount:  # type: ignore[attr-defined]
                continue
            counter = (
                {"contacts_completed": Campaign.contacts_completed + 1}
                if completed
                else {"contacts_failed": Campaign.contacts_failed + 1}
            )
            await db.execute(
                update(Campaign).where(Campaign.id == cc.campaign_id).values(**counter)
            )
            closed += 1
            self.logger.warning(
                "campaign_contact_closed_without_terminal_callback",
                outcome=outcome,
                campaign_id=str(cc.campaign_id),
                campaign_contact_id=str(cc.id),
                provider_call_id=record.provider_call_id,
            )
            if not completed:
                record_campaign_terminal_status_missing()
        return closed

    @staticmethod
    async def _close_unbound_records(db: AsyncSession, campaign_contact_id: uuid.UUID) -> None:
        """Close the attempt's call record when no carrier webhook ever named it."""
        await db.execute(
            update(CallRecord)
            .where(
                CallRecord.campaign_contact_id == campaign_contact_id,
                CallRecord.provider_call_id.is_(None),
                CallRecord.ended_at.is_(None),
            )
            .values(status=CallStatus.FAILED.value, ended_at=datetime.now(UTC))
        )

    async def _free_capacity(self, db: AsyncSession) -> int | None:
        """Lines free for new calls, or ``None`` when admission is off.

        Fails closed (returns 0) when the registry cannot be read.

        Counts what the inbound webhook counts (streams in the registry) plus
        what it cannot see: calls dialled or ringing that have no stream yet
        (call records still initiated/ringing inside ``RINGING_WINDOW``).
        """
        per_worker = call_admission.cap()
        if per_worker == 0:
            return None
        try:
            live = await asyncio.wait_for(
                call_registry.get_call_count_strict(),
                timeout=settings.CALL_ADMISSION_COUNT_TIMEOUT_S,
            )
        except Exception:
            # An unknown count is not zero: dial nothing this tick rather than
            # over-dial past the line cap (fails closed, as #143 does for Redis).
            record_redis_refusal("campaign_admission")
            log_exception(self.logger, "campaign_admission_registry_unavailable", None)
            return 0
        ringing = (
            await db.execute(
                select(func.count(CallRecord.id)).where(
                    CallRecord.ended_at.is_(None),
                    CallRecord.status.in_([CallStatus.INITIATED.value, CallStatus.RINGING.value]),
                    CallRecord.created_at >= datetime.now(UTC) - RINGING_WINDOW,
                )
            )
        ).scalar() or 0
        return max(0, per_worker * call_admission.worker_count() - live - ringing)

    async def _within_outbound_limits(
        self,
        campaign: Campaign,
        db: AsyncSession,
        log: structlog.stdlib.BoundLogger,
        wanted: int,
    ) -> int:
        """How many of ``wanted`` calls the rate and workspace limits allow (0: defer).

        Both are counted from call records under row locks (see ``outbound_limits``),
        so every worker shares them. Rolls back, releasing the locks, when it defers.
        """
        # The per-tick figure only smooths bursts inside one worker; the limit
        # itself is the count of calls started in the last minute.
        window_left = campaign.calls_per_minute - await outbound_limits.campaign_calls_in_window(
            db, campaign.id
        )
        if window_left <= 0:
            log.debug("Deferring dial: calls_per_minute reached")
            await db.rollback()
            return 0
        wanted = min(wanted, window_left)

        # The workspace's outbound cap, across all its campaigns and manual dials.
        workspace = await outbound_limits.lock_workspace(db, campaign.workspace_id)
        free = await outbound_limits.workspace_free_lines(db, workspace, campaign.workspace_id)
        if free is None:
            return wanted
        if free <= 0:
            log.info("Deferring dial: workspace outbound cap reached")
            await db.rollback()
            return 0
        return min(wanted, free)

    async def _claim_contacts(
        self,
        campaign: Campaign,
        db: AsyncSession,
        log: structlog.stdlib.BoundLogger,
        provider: str,
    ) -> list[_Claim]:
        """Pick contacts to dial and mark them CALLING, committed before any dial.

        The campaign row is locked (``FOR UPDATE SKIP LOCKED``) for the length of
        this transaction, so the concurrent-call count and the claim are one
        step even with a dialer loop in every gunicorn worker: a second worker
        skips the campaign for this tick instead of reading the same count.
        """
        locked = (
            await db.execute(
                select(Campaign)
                .where(Campaign.id == campaign.id)
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if locked is None or locked.status != CampaignStatus.RUNNING.value:
            await db.rollback()
            return []

        active_result = await db.execute(
            select(func.count(CampaignContact.id)).where(
                CampaignContact.campaign_id == campaign.id,
                CampaignContact.status == CampaignContactStatus.CALLING.value,
            )
        )
        active_calls = active_result.scalar() or 0

        available_slots = campaign.max_concurrent_calls - active_calls
        if available_slots <= 0:
            log.debug("Max concurrent calls reached", active=active_calls)
            await db.rollback()
            return []

        # Rate limiting: respect calls_per_minute
        calls_per_tick = min(
            campaign.calls_per_minute * POLL_INTERVAL_SECONDS / 60,
            MAX_CALLS_PER_TICK,
            available_slots,
        )
        calls_to_make = int(max(1, calls_per_tick))

        calls_to_make = await self._within_outbound_limits(campaign, db, log, calls_to_make)
        if calls_to_make <= 0:
            return []

        # Admission is reserved here, under the campaign lock and counting calls
        # that have no stream yet, and bounds how many contacts are claimed.
        free = await self._free_capacity(db)
        if free is not None:
            if free <= 0:
                log.info("Deferring dial: all lines in use")
                await db.rollback()
                return []
            calls_to_make = min(calls_to_make, free)

        now = datetime.now(UTC)
        pending_result = await db.execute(
            select(CampaignContact)
            .options(selectinload(CampaignContact.contact))
            .where(
                CampaignContact.campaign_id == campaign.id,
                CampaignContact.status == CampaignContactStatus.PENDING.value,
                CampaignContact.attempts < campaign.max_attempts_per_contact,
                or_(
                    CampaignContact.next_attempt_at.is_(None),
                    CampaignContact.next_attempt_at <= now,
                ),
            )
            .order_by(CampaignContact.priority.desc(), CampaignContact.created_at)
            .limit(calls_to_make)
            .with_for_update(skip_locked=True)
        )
        pending_contacts = pending_result.scalars().all()

        if not pending_contacts:
            remaining_result = await db.execute(
                select(func.count(CampaignContact.id)).where(
                    CampaignContact.campaign_id == campaign.id,
                    CampaignContact.status.in_(
                        [
                            CampaignContactStatus.PENDING.value,
                            CampaignContactStatus.CALLING.value,
                        ]
                    ),
                )
            )
            if (remaining_result.scalar() or 0) == 0:
                log.info("All contacts processed, completing campaign")
                campaign.status = CampaignStatus.COMPLETED.value
                campaign.completed_at = datetime.now(UTC)
                await db.commit()
            else:
                await db.rollback()
            return []

        claims: list[_Claim] = []
        for cc in pending_contacts:
            contact = cc.contact
            if not contact or not contact.phone_number:
                log.warning("Contact missing phone number", contact_id=cc.contact_id)
                cc.status = CampaignContactStatus.SKIPPED.value
                cc.last_call_outcome = "missing_phone"
                continue
            cc.status = CampaignContactStatus.CALLING.value
            cc.attempts += 1
            cc.last_attempt_at = now
            cc.last_call_outcome = "dialing"
            cc.provider_call_id = None
            # The call record exists before the carrier is asked, so the call's
            # webhooks have something to find and the sweeper something to judge.
            record = CallRecord(
                id=uuid.uuid4(),
                user_id=campaign.user_id,
                workspace_id=campaign.workspace_id,
                provider=provider,
                provider_call_id=None,
                agent_id=campaign.agent_id,
                contact_id=contact.id,
                direction=CallDirection.OUTBOUND.value,
                status=CallStatus.INITIATED.value,
                from_number=campaign.from_phone_number,
                to_number=contact.phone_number,
                campaign_contact_id=cc.id,
                created_at=now,
            )
            db.add(record)
            claims.append(_Claim(cc.id, contact.id, contact.phone_number, cc.attempts, record.id))
        await db.commit()
        return claims

    async def _process_campaign(self, campaign: Campaign, db: AsyncSession) -> None:
        """Process a single campaign: claim contacts, commit, then dial them.

        Args:
            campaign: Campaign to process
            db: Database session
        """
        log = self.logger.bind(
            campaign_id=str(campaign.id),
            campaign_name=campaign.name,
        )

        if not await self._agent_can_take_calls(campaign, db, log):
            return

        # Check if within calling hours
        if not self._is_within_calling_hours(campaign):
            log.debug("Outside calling hours")
            return

        # Check if campaign has ended
        if campaign.scheduled_end and datetime.now(UTC) > campaign.scheduled_end:
            log.info("Campaign scheduled end reached, completing")
            campaign.status = CampaignStatus.COMPLETED.value
            campaign.completed_at = datetime.now(UTC)
            await db.commit()
            return

        telephony_service = await self._get_telephony_service(campaign, db)
        if not telephony_service:
            campaign_id = campaign.id
            await db.rollback()
            await self._pause_for_configuration_error(
                db,
                campaign_id,
                "No telephony credentials: add Telnyx or Twilio credentials for this "
                "workspace in Settings, then resume the campaign.",
            )
            return

        try:
            provider = "telnyx" if isinstance(telephony_service, TelnyxService) else "twilio"
            claims = await self._claim_contacts(campaign, db, log, provider)
            for index, claim in enumerate(claims):
                try:
                    if not await self._dial(campaign, claim, telephony_service, db):
                        # A configuration error: every remaining claim would meet
                        # it too. Give them back unspent.
                        await self._release_undialled(db, claims[index + 1 :])
                        break
                except asyncio.CancelledError:
                    # Shutdown mid-pass: the claim being dialled may have gone out
                    # and stays CALLING; the ones not yet tried never did, so
                    # give them back without spending their attempt.
                    with contextlib.suppress(Exception):
                        await db.rollback()
                        await self._release_undialled(db, claims[index + 1 :])
                    raise
                except Exception:
                    # Only reached if recording the outcome failed. The contact
                    # stays CALLING; the sweeper owns it from here.
                    log_exception(
                        log,
                        "Failed to record call outcome",
                        None,
                        contact_id=claim.contact_id,
                        phone=redact_phone(claim.phone_number),
                    )
                    await db.rollback()
        finally:
            if hasattr(telephony_service, "close"):
                await telephony_service.close()

    async def _agent_can_take_calls(
        self, campaign: Campaign, db: AsyncSession, log: structlog.stdlib.BoundLogger
    ) -> bool:
        """False, with the campaign paused, when its agent is inactive or gone.

        Checked before anything is claimed or dialled. An inactive agent's calls
        are answered with a goodbye and hung up (its stream door closes 4003), so
        dialling on would ring real people and spend each contact's attempts.
        Contacts stay pending and untouched; an operator reactivates the agent and
        starts the campaign again. Only a still-running campaign is paused, so a
        concurrent stop is not overwritten.
        """
        agent = await db.get(Agent, campaign.agent_id)
        if agent is not None and agent.is_active:
            return True
        reason = "agent is missing" if agent is None else "agent is inactive"
        await db.execute(
            update(Campaign)
            .where(Campaign.id == campaign.id, Campaign.status == CampaignStatus.RUNNING.value)
            .values(
                status=CampaignStatus.PAUSED.value,
                last_error=f"Paused: the campaign's {reason}. Activate it, then start the campaign.",
                last_error_at=datetime.now(UTC),
            )
        )
        await db.commit()
        log.warning("campaign_paused_agent_inactive", campaign_id=str(campaign.id), reason=reason)
        return False

    def _is_within_calling_hours(self, campaign: Campaign) -> bool:
        """Check if current time is within campaign calling hours.

        Args:
            campaign: Campaign to check

        Returns:
            True if within calling hours, False otherwise
        """
        # Get current time in campaign timezone
        tz = pytz.timezone(campaign.timezone or "UTC")
        now = datetime.now(tz)

        # Day restriction (0=Monday, 6=Sunday) applies whether or not hours are set.
        # None and [] both mean every day.
        if campaign.calling_days and now.weekday() not in campaign.calling_days:
            return False

        # If no calling hours configured, any time of an allowed day is fine
        if not campaign.calling_hours_start or not campaign.calling_hours_end:
            return True

        # Check time
        current_time = now.time()
        return campaign.calling_hours_start <= current_time <= campaign.calling_hours_end

    async def _get_telephony_service(
        self, campaign: Campaign, db: AsyncSession
    ) -> TelnyxService | TwilioService | None:
        """Get telephony service for a campaign.

        Args:
            campaign: Campaign to get service for
            db: Database session

        Returns:
            Telephony service or None if not configured
        """
        # Get user API keys for the campaign's workspace
        user_settings = await get_user_api_keys(
            campaign.user_id,
            db,
            workspace_id=campaign.workspace_id,
        )

        if not user_settings:
            return None

        # Prefer Telnyx, fall back to Twilio
        if user_settings.telnyx_api_key:
            return TelnyxService.from_user_settings(user_settings)

        if user_settings.twilio_account_sid and user_settings.twilio_auth_token:
            return TwilioService(
                account_sid=user_settings.twilio_account_sid,
                auth_token=user_settings.twilio_auth_token,
            )

        return None

    @staticmethod
    async def _release_undialled(
        db: AsyncSession, claims: list[_Claim], outcome: str = "released_undialled"
    ) -> None:
        """Return claimed-but-never-dialled contacts to PENDING, attempt refunded."""
        if not claims:
            return
        await db.execute(
            update(CampaignContact)
            .where(
                CampaignContact.id.in_([c.campaign_contact_id for c in claims]),
                CampaignContact.status == CampaignContactStatus.CALLING.value,
            )
            .values(
                status=CampaignContactStatus.PENDING.value,
                attempts=CampaignContact.attempts - 1,
                last_call_outcome=outcome,
            )
        )
        await db.execute(
            delete(CallRecord).where(
                CallRecord.id.in_([c.record_id for c in claims]),
                CallRecord.provider_call_id.is_(None),
            )
        )
        await db.commit()

    async def _pause_for_configuration_error(
        self, db: AsyncSession, campaign_id: uuid.UUID, message: str
    ) -> None:
        """Stop a campaign that cannot dial because of its configuration.

        Retrying cannot fix a missing id or credential, so nothing is retried and
        no attempt is spent: the campaign is paused with the reason on
        ``last_error`` (shown by the campaigns API), and a person resumes it once
        the setting is fixed.
        """
        self.logger.error(
            "Campaign paused: configuration error",
            campaign_id=str(campaign_id),
            reason=message,
        )
        await db.execute(
            update(Campaign)
            .where(Campaign.id == campaign_id, Campaign.status == CampaignStatus.RUNNING.value)
            .values(
                status=CampaignStatus.PAUSED.value,
                last_error=message,
                last_error_at=datetime.now(UTC),
                error_count=Campaign.error_count + 1,
            )
        )
        await db.commit()

    async def _dial(
        self,
        campaign: Campaign,
        claim: _Claim,
        telephony_service: TelnyxService | TwilioService,
        db: AsyncSession,
    ) -> bool:
        """Place the carrier call for a contact already committed as CALLING.

        The carrier request runs with no transaction open. Afterwards the carrier
        call id is recorded; a failure moves the contact to a retryable state.
        Whatever happens here, the contact is never left PENDING while a call may
        have been placed, so a crash cannot cause a silent re-dial.

        Returns False when the dial hit a configuration error (the campaign has
        been paused and this claim given back unspent), True otherwise.
        """
        log = self.logger.bind(
            campaign_id=str(campaign.id),
            contact_id=claim.contact_id,
            phone=redact_phone(claim.phone_number),
        )
        provider = "telnyx" if isinstance(telephony_service, TelnyxService) else "twilio"
        webhook_url = (
            f"{self.base_url}/webhooks/{provider}/answer"
            f"?agent_id={campaign.agent_id}"
            f"&campaign_id={campaign.id}"
            f"&campaign_contact_id={claim.campaign_contact_id}"
        )
        # Telnyx's dial response names no call, so the claimed record is found by a
        # signed call_ref on the answer and status URLs; the first verified
        # webhook binds the carrier's id to it (agent-scoped, in the API layer).
        dial_extra: dict[str, Any] = {}
        if provider == "telnyx":
            ref = quote(mint_call_ref(claim.record_id), safe="")
            webhook_url += f"&call_ref={ref}"
            dial_extra["status_callback_url"] = (
                f"{self.base_url}/webhooks/telnyx/status?call_ref={ref}"
            )
        log.info("Initiating campaign call", webhook_url=webhook_url)

        still_calling = and_(
            CampaignContact.id == claim.campaign_contact_id,
            CampaignContact.status == CampaignContactStatus.CALLING.value,
        )
        try:
            call_info = await telephony_service.initiate_call(
                to_number=claim.phone_number,
                from_number=campaign.from_phone_number,
                webhook_url=webhook_url,
                agent_id=str(campaign.agent_id),
                **dial_extra,
            )
        except TelnyxConfigError as e:
            campaign_id = campaign.id
            await db.rollback()
            await self._release_undialled(db, [claim], outcome="configuration_error")
            await self._pause_for_configuration_error(db, campaign_id, str(e))
            return False
        except Exception as e:
            log_exception(log, "Failed to initiate call", None)
            values: dict[str, Any]
            failed = False
            ambiguous = is_ambiguous_send_failure(e)
            if ambiguous:
                # The call may have been placed. Retrying could ring the contact
                # twice, so do not: mark it for a person to check.
                values = {
                    "status": CampaignContactStatus.FAILED.value,
                    "last_call_outcome": "initiation_unconfirmed",
                }
                failed = True
            elif claim.attempts < campaign.max_attempts_per_contact:
                values = {
                    "status": CampaignContactStatus.PENDING.value,
                    "last_call_outcome": "initiation_failed",
                    "next_attempt_at": datetime.now(UTC)
                    + timedelta(minutes=campaign.retry_delay_minutes),
                }
                log.info("Scheduling retry after initiation failure")
            else:
                values = {
                    "status": CampaignContactStatus.FAILED.value,
                    "last_call_outcome": "initiation_failed",
                }
                failed = True
            await db.execute(update(CampaignContact).where(still_calling).values(**values))
            if not ambiguous:
                # Nothing was placed: close the attempt's record. An ambiguous
                # one stays open, so a call that did go out can still find it.
                await self._close_unbound_records(db, claim.campaign_contact_id)
            if failed:
                await db.execute(
                    update(Campaign)
                    .where(Campaign.id == campaign.id)
                    .values(contacts_failed=Campaign.contacts_failed + 1)
                )
            await db.commit()
            return True

        # An id in the dial response is a convenience, not the correlation: the
        # carrier's documented Telnyx dial response has none. The call record's
        # id is set only by a carrier webhook (that is what tells the sweeper the
        # carrier has heard of the call), so it is kept on the contact alone.
        call_id = getattr(call_info, "call_id", None) or None
        ok_values: dict[str, Any] = {"last_call_outcome": call_info.status.value}
        if call_id:
            ok_values["provider_call_id"] = call_id
        await db.execute(update(CampaignContact).where(still_calling).values(**ok_values))
        await db.execute(
            update(Campaign)
            .where(Campaign.id == campaign.id)
            .values(contacts_called=Campaign.contacts_called + 1)
        )
        await db.commit()
        log.info(
            "Campaign call initiated",
            call_id=call_info.call_id or None,
            status=call_info.status.value,
        )
        return True


# Global worker instance
_campaign_worker: CampaignWorker | None = None


async def start_campaign_worker(base_url: str = "http://localhost:8000") -> CampaignWorker:
    """Start the global campaign worker.

    Args:
        base_url: Base URL for webhook callbacks

    Returns:
        Campaign worker instance
    """
    global _campaign_worker
    if _campaign_worker is None:
        _campaign_worker = CampaignWorker(base_url=base_url)
        await _campaign_worker.start()
    return _campaign_worker


async def stop_campaign_worker() -> None:
    """Stop the global campaign worker."""
    global _campaign_worker
    if _campaign_worker:
        await _campaign_worker.stop()
        _campaign_worker = None


def get_campaign_worker() -> CampaignWorker | None:
    """Get the global campaign worker instance.

    Returns:
        Campaign worker or None if not started
    """
    return _campaign_worker
