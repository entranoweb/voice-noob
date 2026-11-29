"""CRM tools for voice agents - bookings, contacts, appointments."""

import uuid
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from app.core.cache import cache_invalidate
from app.core.limits import NOTES_MAX_CHARS
from app.core.log_redaction import describe_text, log_exception
from app.core.safe_errors import tool_failure
from app.models.appointment import Appointment
from app.models.contact import Contact
from app.services.call_context import CallContext, normalise_phone, same_phone

logger = structlog.get_logger()


CANCEL_REASON_MAX_CHARS = 500  # a spoken reason; it is appended to notes

# Said aloud by the agent, so plain. Never says whether a record exists.
NO_VERIFIED_CALLER = (
    "I can only open customer records during a phone call from the customer's own "
    "number, and I don't have a verified number for this conversation, so I can't "
    "do that here."
)
NOT_YOUR_NUMBER = (
    "I can only look at or change records for the number this call is coming from, "
    "so I can't do that for another number."
)


def is_callers_number(spoken: str | None, caller_number: str | None) -> bool:
    """Whether a number the model passed is the verified caller's.

    The model hears digits, not "+" and country codes, so besides an exact
    ``same_phone`` match a national-format number (country code and any leading
    zeros left off, at least 7 digits) that ends the caller's number also counts.
    Anything else is someone else's number.
    """
    if same_phone(spoken, caller_number):
        return True
    caller = normalise_phone(caller_number)
    if caller is None or not spoken:
        return False
    digits = "".join(ch for ch in spoken if ch.isdigit()).lstrip("0")
    return len(digits) >= 7 and caller.lstrip("+").endswith(digits)  # noqa: PLR2004


def _digits_only(column: Any) -> Any:
    """The column with phone formatting removed, in SQL (works on SQLite and Postgres)."""
    for ch in (" ", "-", "(", ")", "."):
        column = func.replace(column, ch, "")
    return column


class CRMTools:
    """Internal CRM tools for voice agents.

    Provides tools for:
    - Looking up customers by phone/email/name
    - Creating new contacts
    - Checking appointment availability
    - Booking appointments
    - Viewing upcoming appointments
    - Canceling appointments
    """

    def __init__(
        self,
        db: AsyncSession,
        user_id: int,
        workspace_id: uuid.UUID | None = None,
    ) -> None:
        """Initialize CRM tools.

        Args:
            db: Database session
            user_id: User ID (agent owner) - integer matching Contact.user_id
            workspace_id: Workspace UUID for scoping contacts
        """
        self.db = db
        self.user_id = user_id
        self.workspace_id = workspace_id
        self.logger = logger.bind(
            component="crm_tools", user_id=user_id, workspace_id=str(workspace_id)
        )

    @staticmethod
    def get_tool_definitions() -> list[dict[str, Any]]:
        """Get OpenAI function calling tool definitions.

        Returns:
            List of tool definitions for GPT Realtime API (uses nested function format)
        """
        return [
            {
                "type": "function",
                "name": "search_customer",
                "description": "Search for a customer by phone number, email, or name",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "query": {
                            "type": "string",
                            "description": "Phone number, email, or name to search for",
                        },
                    },
                    "required": ["query"],
                },
            },
            {
                "type": "function",
                "name": "create_contact",
                "description": "Create a new contact/customer in the CRM. REQUIRED: first_name and phone_number. OPTIONAL: last_name, email, company_name. Do NOT ask for optional fields unless the customer volunteers the information.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "first_name": {
                            "type": "string",
                            "description": "REQUIRED. Customer's first name. Cannot be empty.",
                        },
                        "phone_number": {
                            "type": "string",
                            "description": "REQUIRED. Customer's phone number (7-20 digits). Format: digits only or E.164 format.",
                        },
                        "last_name": {
                            "type": "string",
                            "description": "OPTIONAL. Customer's last name. Only collect if volunteered.",
                        },
                        "email": {
                            "type": "string",
                            "description": "OPTIONAL. Customer's email address. Only collect if volunteered.",
                        },
                        "company_name": {
                            "type": "string",
                            "description": "OPTIONAL. Company or organization name. Only collect if volunteered.",
                        },
                    },
                    "required": ["first_name", "phone_number"],
                },
            },
            {
                "type": "function",
                "name": "check_availability",
                "description": "Check available appointment time slots for a specific date",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "date": {
                            "type": "string",
                            "description": "Date to check in YYYY-MM-DD format",
                        },
                        "duration_minutes": {
                            "type": "integer",
                            "description": "Desired appointment duration in minutes (default 30)",
                        },
                    },
                    "required": ["date"],
                },
            },
            {
                "type": "function",
                "name": "book_appointment",
                "description": "Book an appointment for a customer",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "contact_phone": {
                            "type": "string",
                            "description": "Customer's phone number",
                        },
                        "scheduled_at": {
                            "type": "string",
                            "description": "Appointment date and time in ISO 8601 format (YYYY-MM-DDTHH:MM:SS)",
                        },
                        "duration_minutes": {
                            "type": "integer",
                            "description": "Duration in minutes (default 30)",
                        },
                        "service_type": {
                            "type": "string",
                            "description": "Type of service/appointment",
                        },
                        "notes": {"type": "string", "description": "Additional notes"},
                    },
                    "required": ["contact_phone", "scheduled_at"],
                },
            },
            {
                "type": "function",
                "name": "list_appointments",
                "description": "List upcoming appointments, optionally filtered by date or contact",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "contact_phone": {
                            "type": "string",
                            "description": "Filter by customer phone number",
                        },
                        "start_date": {
                            "type": "string",
                            "description": "Start date in YYYY-MM-DD format",
                        },
                        "end_date": {
                            "type": "string",
                            "description": "End date in YYYY-MM-DD format",
                        },
                        "status": {
                            "type": "string",
                            "description": "Filter by status (scheduled, completed, cancelled, no_show)",
                        },
                    },
                    "required": [],
                },
            },
            {
                "type": "function",
                "name": "cancel_appointment",
                "description": "Cancel an existing appointment",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "appointment_id": {
                            "type": "integer",
                            "description": "Appointment ID to cancel",
                        },
                        "reason": {"type": "string", "description": "Cancellation reason"},
                    },
                    "required": ["appointment_id"],
                },
            },
            {
                "type": "function",
                "name": "reschedule_appointment",
                "description": "Reschedule an existing appointment to a new time",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "appointment_id": {
                            "type": "integer",
                            "description": "Appointment ID to reschedule",
                        },
                        "new_scheduled_at": {
                            "type": "string",
                            "description": "New appointment time in ISO 8601 format",
                        },
                    },
                    "required": ["appointment_id", "new_scheduled_at"],
                },
            },
        ]

    @staticmethod
    def _verified(call_context: CallContext | None) -> CallContext | None:
        """The context if it names a caller number and a workspace, else None."""
        if (
            call_context is None
            or call_context.caller_number is None
            or call_context.workspace_id is None
        ):
            return None
        return call_context

    @staticmethod
    def _refusal(message: str = NO_VERIFIED_CALLER) -> dict[str, Any]:
        return {"success": False, "error": message}

    async def _callers_contacts(self, ctx: CallContext, extra: Any = None) -> list[Contact]:
        """Contacts in the call's workspace whose phone matches the caller's number.

        The match is ``same_phone`` (strict E.164 after dropping formatting), made
        in Python on top of a SQL prefilter on the number's last digits, so a
        stored ``+1 (555) 000-1111`` matches and a different number does not.
        """
        assert ctx.caller_number is not None
        tail = ctx.caller_number[-6:]
        stmt = select(Contact).where(
            Contact.workspace_id == ctx.workspace_id,
            _digits_only(Contact.phone_number).like(f"%{tail}"),
        )
        if extra is not None:
            stmt = stmt.where(extra)
        result = await self.db.execute(stmt)
        return [c for c in result.scalars().all() if same_phone(c.phone_number, ctx.caller_number)]

    async def search_customer(
        self, query: str, *, call_context: CallContext | None = None
    ) -> dict[str, Any]:
        """Search the caller's own customer record by phone, email, or name.

        Only contacts in the call's workspace whose phone matches the verified
        caller's number can be found; a query for anyone else finds nothing.

        Args:
            query: Search query
            call_context: The server's record of who is on the line

        Returns:
            The caller's record(s) or a plain refusal
        """
        ctx = self._verified(call_context)
        if ctx is None:
            return self._refusal()
        try:
            # No text match against the stored phone: results are already limited to
            # the caller's number, and a number as spoken ("555-000-1111") would not
            # match the stored one. The caller's own number, in any format, simply
            # means "me"; any other text is matched against email and name.
            full_name = func.concat(Contact.first_name, " ", func.coalesce(Contact.last_name, ""))
            search_conditions = (
                (Contact.email.ilike(f"%{query}%"))
                | (Contact.first_name.ilike(f"%{query}%"))
                | (Contact.last_name.ilike(f"%{query}%"))
                | (full_name.ilike(f"%{query}%"))
            )
            asks_for_self = is_callers_number(query, ctx.caller_number)
            contacts = await self._callers_contacts(
                ctx, None if asks_for_self else search_conditions
            )

            if not contacts:
                return {
                    "success": True,
                    "found": False,
                    "message": f"No customer found matching '{query}'",
                }

            # Return first match (or all if multiple)
            customer_data = [
                {
                    "id": c.id,
                    "name": f"{c.first_name} {c.last_name or ''}".strip(),
                    "phone": c.phone_number,
                    "email": c.email,
                    "company": c.company_name,
                    "status": c.status,
                }
                for c in contacts[:3]  # Limit to 3 results
            ]

            return {
                "success": True,
                "found": True,
                "count": len(customer_data),
                "customers": customer_data,
            }

        except Exception as e:
            log_exception(self.logger, "search_customer_failed", e, query=describe_text(query))
            return tool_failure(e, "customer records system")

    def _over_cap(
        self, tool: str, fields: dict[str, tuple[str | None, int]]
    ) -> dict[str, Any] | None:
        """Refuse a live-call argument longer than its column or cap.

        Returns the tool's failure answer, worded so the agent can say it aloud and
        does not claim anything was saved, or None when every field fits. The log
        carries the field name and length, never the value.
        """
        for field, (value, cap) in fields.items():
            if value is not None and len(value) > cap:
                self.logger.warning(
                    "tool_argument_over_cap", tool=tool, field=field, length=len(value), cap=cap
                )
                label = field.replace("_", " ")
                return {
                    "success": False,
                    "error": (
                        f"The {label} is too long, so nothing was saved. "
                        "Ask for a shorter one and try again."
                    ),
                }
        return None

    async def create_contact(
        self,
        first_name: str,
        phone_number: str,
        last_name: str | None = None,
        email: str | None = None,
        company_name: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Create a new contact.

        On a phone call the contact can only be the caller: the number must be the
        verified caller's and is stored in its normalised form. With no call
        context (browser test, embed) the contact is created as given; nothing
        existing is read or changed.

        Args:
            first_name: First name
            phone_number: Phone number
            last_name: Last name
            email: Email
            company_name: Company
            call_context: The server's record of who is on the line

        Returns:
            Created contact info
        """
        workspace_id = self.workspace_id
        if call_context is not None:
            ctx = self._verified(call_context)
            if ctx is None:
                return self._refusal()
            if not is_callers_number(phone_number, ctx.caller_number):
                return self._refusal(NOT_YOUR_NUMBER)
            phone_number = ctx.caller_number or phone_number
            workspace_id = ctx.workspace_id
        too_long = self._over_cap(
            "create_contact",
            {
                "first_name": (first_name, 100),
                "last_name": (last_name, 100),
                "email": (email, 255),
                "company_name": (company_name, 255),
            },
        )
        if too_long:
            return too_long
        try:
            contact = Contact(
                user_id=self.user_id,
                workspace_id=workspace_id,
                first_name=first_name,
                last_name=last_name,
                phone_number=phone_number,
                email=email,
                company_name=company_name,
                status="new",
            )

            self.db.add(contact)
            await self.db.commit()
            await self.db.refresh(contact)

            # Invalidate CRM caches so new contacts appear immediately in the UI
            try:
                await cache_invalidate(f"crm:contacts:list:{self.user_id}:*")
                await cache_invalidate("crm:stats:*")
                self.logger.debug("invalidated_crm_cache_after_create_contact")
            except Exception:
                self.logger.exception("failed_to_invalidate_cache_after_create_contact")

            return {
                "success": True,
                "contact_id": contact.id,
                "message": f"Created contact for {first_name} {last_name or ''}",
            }

        except Exception as e:
            log_exception(self.logger, "create_contact_failed", e)
            return tool_failure(e, "customer records system")

    async def check_availability(
        self,
        date: str,
        duration_minutes: int = 30,  # noqa: ARG002
    ) -> dict[str, Any]:
        """Check available time slots for a date.

        Args:
            date: Date in YYYY-MM-DD format
            duration_minutes: Desired duration (reserved for future use)

        Returns:
            Available time slots
        """
        try:
            # Parse date
            target_date = datetime.strptime(date, "%Y-%m-%d").date()

            # Get existing appointments for that day - filtered by workspace or user
            base_stmt = (
                select(Appointment)
                .join(Contact)
                .where(
                    Appointment.scheduled_at >= datetime.combine(target_date, datetime.min.time()),
                    Appointment.scheduled_at < datetime.combine(target_date, datetime.max.time()),
                    Appointment.status == "scheduled",
                )
            )

            if self.workspace_id:
                stmt = base_stmt.where(Contact.workspace_id == self.workspace_id)
            else:
                stmt = base_stmt.where(Contact.user_id == self.user_id)

            result = await self.db.execute(stmt)
            booked_appointments = list(result.scalars().all())

            # Simple availability: 9 AM to 5 PM, hourly slots
            available_slots = []
            for hour in range(9, 17):  # 9 AM to 5 PM
                slot_time = datetime.combine(target_date, datetime.min.time()).replace(hour=hour)

                # Check if slot conflicts with existing appointments
                is_available = True
                for apt in booked_appointments:
                    if apt.scheduled_at.hour == hour:
                        is_available = False
                        break

                if is_available:
                    available_slots.append(slot_time.isoformat())

            return {
                "success": True,
                "date": date,
                "available_slots": available_slots,
                "total_available": len(available_slots),
            }

        except Exception as e:
            log_exception(self.logger, "check_availability_failed", e)
            return tool_failure(e, "customer records system")

    async def book_appointment(
        self,
        contact_phone: str,
        scheduled_at: str,
        duration_minutes: int = 30,
        service_type: str | None = None,
        notes: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Book an appointment for the caller.

        The number must be the verified caller's, and the contact is the one the
        call's workspace holds for it. Refused when there is no call context.

        Args:
            contact_phone: Customer phone number
            scheduled_at: ISO 8601 datetime
            duration_minutes: Duration
            service_type: Service type
            notes: Notes
            call_context: The server's record of who is on the line

        Returns:
            Booking confirmation
        """
        ctx = self._verified(call_context)
        if ctx is None:
            return self._refusal()
        if not is_callers_number(contact_phone, ctx.caller_number):
            return self._refusal(NOT_YOUR_NUMBER)
        too_long = self._over_cap(
            "book_appointment",
            {"service_type": (service_type, 100), "notes": (notes, NOTES_MAX_CHARS)},
        )
        if too_long:
            return too_long
        try:
            contacts = await self._callers_contacts(ctx)
            contact = contacts[0] if contacts else None

            if not contact:
                return {
                    "success": False,
                    "error": "No contact found with that number. Please create the contact first.",
                }

            # Parse datetime and handle timezone
            appointment_time = datetime.fromisoformat(scheduled_at.replace("Z", "+00:00"))

            # If datetime is naive (no timezone), interpret it in workspace timezone
            if appointment_time.tzinfo is None and ctx.workspace_id:
                from zoneinfo import ZoneInfo

                from app.models.workspace import Workspace

                # Get workspace timezone
                ws_result = await self.db.execute(
                    select(Workspace).where(Workspace.id == ctx.workspace_id)
                )
                workspace = ws_result.scalar_one_or_none()
                if workspace and workspace.settings:
                    tz_name = workspace.settings.get("timezone", "UTC")
                    try:
                        tz = ZoneInfo(tz_name)
                        # Interpret the naive datetime as being in workspace timezone
                        appointment_time = appointment_time.replace(tzinfo=tz)
                        self.logger.info(
                            "interpreted_naive_datetime",
                            original=scheduled_at,
                            timezone=tz_name,
                            result=appointment_time.isoformat(),
                        )
                    except Exception as tz_error:
                        self.logger.warning(
                            "timezone_conversion_failed",
                            timezone=tz_name,
                            error=str(tz_error),
                        )

            # Create appointment (inherit workspace_id from contact)
            appointment = Appointment(
                contact_id=contact.id,
                workspace_id=contact.workspace_id,
                scheduled_at=appointment_time,
                duration_minutes=duration_minutes,
                service_type=service_type,
                notes=notes,
                status="scheduled",
            )

            self.db.add(appointment)
            await self.db.commit()
            await self.db.refresh(appointment)

            # Invalidate CRM stats cache after booking
            try:
                await cache_invalidate("crm:stats:*")
                self.logger.debug("invalidated_crm_cache_after_book_appointment")
            except Exception:
                self.logger.exception("failed_to_invalidate_cache_after_book_appointment")

            return {
                "success": True,
                "appointment_id": appointment.id,
                "scheduled_at": appointment.scheduled_at.isoformat(),
                "duration_minutes": appointment.duration_minutes,
                "message": f"Appointment booked for {contact.first_name} on {appointment.scheduled_at.strftime('%B %d at %I:%M %p')}",
            }

        except Exception as e:
            log_exception(self.logger, "book_appointment_failed", e)
            return tool_failure(e, "customer records system")

    async def list_appointments(
        self,
        contact_phone: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        status: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """List the caller's own appointments.

        Only appointments of the contact(s) matching the verified caller's number
        in the call's workspace. Names and phone numbers are not returned.

        Args:
            contact_phone: Filter by phone
            start_date: Start date filter
            end_date: End date filter
            status: Status filter
            call_context: The server's record of who is on the line

        Returns:
            List of appointments
        """
        ctx = self._verified(call_context)
        if ctx is None:
            return self._refusal()
        if contact_phone and not is_callers_number(contact_phone, ctx.caller_number):
            return self._refusal(NOT_YOUR_NUMBER)
        try:
            contact_ids = [c.id for c in await self._callers_contacts(ctx)]
            stmt = select(Appointment).where(Appointment.contact_id.in_(contact_ids))

            if start_date:
                start_dt = datetime.strptime(start_date, "%Y-%m-%d")
                stmt = stmt.where(Appointment.scheduled_at >= start_dt)

            if end_date:
                end_dt = datetime.strptime(end_date, "%Y-%m-%d")
                stmt = stmt.where(Appointment.scheduled_at <= end_dt)

            if status:
                stmt = stmt.where(Appointment.status == status)
            else:
                stmt = stmt.where(Appointment.status == "scheduled")

            stmt = stmt.order_by(Appointment.scheduled_at)

            result = await self.db.execute(stmt)
            appointments = list(result.scalars().all())

            appointment_list = [
                {
                    "id": apt.id,
                    "scheduled_at": apt.scheduled_at.isoformat(),
                    "duration_minutes": apt.duration_minutes,
                    "service_type": apt.service_type,
                    "status": apt.status,
                }
                for apt in appointments
            ]

            return {
                "success": True,
                "total": len(appointment_list),
                "appointments": appointment_list,
            }

        except Exception as e:
            log_exception(self.logger, "list_appointments_failed", e)
            return tool_failure(e, "customer records system")

    async def cancel_appointment(
        self,
        appointment_id: int,
        reason: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Cancel one of the caller's own appointments.

        Args:
            appointment_id: Appointment ID
            reason: Cancellation reason
            call_context: The server's record of who is on the line

        Returns:
            Cancellation confirmation
        """
        too_long = self._over_cap(
            "cancel_appointment", {"reason": (reason, CANCEL_REASON_MAX_CHARS)}
        )
        if too_long:
            return too_long
        ctx = self._verified(call_context)
        if ctx is None:
            return self._refusal()
        try:
            contact_ids = [c.id for c in await self._callers_contacts(ctx)]
            stmt = (
                select(Appointment)
                .options(undefer(Appointment.notes))  # deferred, and read below
                .where(
                    Appointment.id == appointment_id,
                    Appointment.contact_id.in_(contact_ids),
                )
            )

            result = await self.db.execute(stmt)
            appointment = result.scalar_one_or_none()

            if not appointment:
                return {
                    "success": False,
                    "error": f"Appointment {appointment_id} not found",
                }

            if appointment.status == "cancelled":
                # Already cancelled: report the state, do not append the reason again.
                return {
                    "success": True,
                    "appointment_id": appointment_id,
                    "message": (
                        f"Appointment on {appointment.scheduled_at.strftime('%B %d at %I:%M %p')}"
                        " was already cancelled"
                    ),
                }

            # Update status
            appointment.status = "cancelled"
            if reason:
                appointment.notes = (
                    f"{appointment.notes}\n\nCancellation reason: {reason}"
                    if appointment.notes
                    else f"Cancellation reason: {reason}"
                )

            await self.db.commit()

            return {
                "success": True,
                "appointment_id": appointment_id,
                "message": f"Appointment on {appointment.scheduled_at.strftime('%B %d at %I:%M %p')} has been cancelled",
            }

        except Exception as e:
            log_exception(self.logger, "cancel_appointment_failed", e)
            return tool_failure(e, "customer records system")

    async def reschedule_appointment(
        self,
        appointment_id: int,
        new_scheduled_at: str,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Reschedule one of the caller's own appointments.

        Args:
            appointment_id: Appointment ID
            new_scheduled_at: New datetime in ISO 8601 format
            call_context: The server's record of who is on the line

        Returns:
            Reschedule confirmation
        """
        ctx = self._verified(call_context)
        if ctx is None:
            return self._refusal()
        try:
            contact_ids = [c.id for c in await self._callers_contacts(ctx)]
            stmt = select(Appointment).where(
                Appointment.id == appointment_id,
                Appointment.contact_id.in_(contact_ids),
            )

            result = await self.db.execute(stmt)
            appointment = result.scalar_one_or_none()

            if not appointment:
                return {
                    "success": False,
                    "error": f"Appointment {appointment_id} not found",
                }

            # Parse new datetime
            new_time = datetime.fromisoformat(new_scheduled_at.replace("Z", "+00:00"))

            old_time = appointment.scheduled_at
            appointment.scheduled_at = new_time

            await self.db.commit()

            return {
                "success": True,
                "appointment_id": appointment_id,
                "old_time": old_time.strftime("%B %d at %I:%M %p"),
                "new_time": new_time.strftime("%B %d at %I:%M %p"),
                "message": f"Appointment rescheduled from {old_time.strftime('%B %d at %I:%M %p')} to {new_time.strftime('%B %d at %I:%M %p')}",
            }

        except Exception as e:
            log_exception(self.logger, "reschedule_appointment_failed", e)
            return tool_failure(e, "customer records system")

    async def execute_tool(  # noqa: PLR0911
        self,
        tool_name: str,
        arguments: dict[str, Any],
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Execute a CRM tool by name.

        Args:
            tool_name: Tool name
            arguments: Tool arguments (from the model; never trusted for identity)
            call_context: The server's record of who is on the line

        Returns:
            Tool result
        """
        if tool_name == "search_customer":
            return await self.search_customer(**arguments, call_context=call_context)
        if tool_name == "create_contact":
            return await self.create_contact(**arguments, call_context=call_context)
        if tool_name == "check_availability":
            return await self.check_availability(**arguments)
        if tool_name == "book_appointment":
            return await self.book_appointment(**arguments, call_context=call_context)
        if tool_name == "list_appointments":
            return await self.list_appointments(**arguments, call_context=call_context)
        if tool_name == "cancel_appointment":
            return await self.cancel_appointment(**arguments, call_context=call_context)
        if tool_name == "reschedule_appointment":
            return await self.reschedule_appointment(**arguments, call_context=call_context)
        return {"success": False, "error": f"Unknown tool: {tool_name}"}
