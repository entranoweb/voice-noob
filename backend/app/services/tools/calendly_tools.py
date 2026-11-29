"""Calendly integration tools for voice agents."""

from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any
from urllib.parse import urlencode

import httpx
import structlog

from app.core.log_redaction import log_exception
from app.core.safe_errors import NOT_FOUND, UNAVAILABLE, tool_failure, upstream_failure
from app.services.call_context import CallContext, same_phone
from app.services.tools.crm_tools import NO_VERIFIED_CALLER
from app.services.tools.path_ids import encode_path_id, invalid_id_result

logger = structlog.get_logger()

EVENT_NOT_FOUND = "Event not found"
# At most this many of the account's events are opened to look for the caller's.
# Hitting the cap with more pages left is a failure to check, never an empty list.
LIST_SCAN_LIMIT = 200
LIST_PAGE_SIZE = 100
INVITEE_PAGE_LIMIT = 10
CHECK_FAILED_TEXT = "I couldn't check your bookings right now. Please try again in a moment."
SHARED_EVENT_TEXT = (
    "That booking has other people on it, so I can't cancel it for you here. "
    "I can only cancel a booking that is just yours."
)

# Event types and availability are not anyone's personal record; the scheduling
# link is a blank single-use link. These stay unbound.
_UNBOUND_TOOLS = frozenset(
    {"calendly_get_event_types", "calendly_get_availability", "calendly_create_scheduling_link"}
)


def _refusal(message: str = NO_VERIFIED_CALLER) -> dict[str, Any]:
    return {"success": False, "error": message}


def _check_failed() -> dict[str, Any]:
    """The bookings could not be read; this says nothing about whether any exist."""
    return {"success": False, "error": CHECK_FAILED_TEXT, "error_code": UNAVAILABLE}


def _not_found() -> dict[str, Any]:
    """The one result for an event that does not exist and one that is not the caller's."""
    return {"success": False, "error": EVENT_NOT_FOUND, "error_code": NOT_FOUND}


def _caller_number(call_context: CallContext | None) -> str | None:
    return call_context.caller_number if call_context is not None else None


def _is_callers_invitee(invitee: dict[str, Any], caller: str) -> bool:
    """Calendly records a phone only as the invitee's text-reminder number."""
    return same_phone(invitee.get("text_reminder_number"), caller)


ToolHandler = Callable[..., Awaitable[dict[str, Any]]]


class CalendlyTools:
    """Calendly API integration tools.

    Provides tools for:
    - Getting user info and organization
    - Listing event types
    - Getting available time slots
    - Scheduling events
    - Listing scheduled events
    - Canceling events
    """

    BASE_URL = "https://api.calendly.com"

    def __init__(self, access_token: str) -> None:
        """Initialize Calendly tools.

        Args:
            access_token: Calendly Personal Access Token
        """
        self.access_token = access_token
        self._client: httpx.AsyncClient | None = None
        self._user_uri: str | None = None
        self._organization_uri: str | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.BASE_URL,
                headers={
                    "Authorization": f"Bearer {self.access_token}",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        return self._client

    async def close(self) -> None:
        """Close HTTP client."""
        if self._client:
            await self._client.aclose()
            self._client = None

    @staticmethod
    def get_tool_definitions() -> list[dict[str, Any]]:
        """Get OpenAI function calling tool definitions."""
        return [
            {
                "type": "function",
                "function": {
                    "name": "calendly_get_event_types",
                    "description": "Get available event types (meeting types) that can be scheduled",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "active": {
                                "type": "boolean",
                                "description": "Filter by active status (default: true)",
                            },
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calendly_get_availability",
                    "description": "Get available time slots for a specific event type",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "event_type_uri": {
                                "type": "string",
                                "description": "The event type URI (from calendly_get_event_types)",
                            },
                            "start_time": {
                                "type": "string",
                                "description": "Start of availability window (ISO 8601 format)",
                            },
                            "end_time": {
                                "type": "string",
                                "description": "End of availability window (ISO 8601 format)",
                            },
                        },
                        "required": ["event_type_uri", "start_time", "end_time"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calendly_create_scheduling_link",
                    "description": "Generate a one-time booking link to send to a customer. The link allows them to choose an available time slot. Note: Calendly API does not support direct booking - customers must use the link to self-schedule.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "invitee_email": {
                                "type": "string",
                                "description": "Email of the person being invited (pre-fills the booking form)",
                            },
                            "invitee_name": {
                                "type": "string",
                                "description": "Name of the person being invited (pre-fills the booking form)",
                            },
                        },
                        "required": ["invitee_email"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calendly_list_events",
                    "description": "List the caller's own scheduled events/appointments",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "status": {
                                "type": "string",
                                "enum": ["active", "canceled"],
                                "description": "Filter by event status",
                            },
                            "min_start_time": {
                                "type": "string",
                                "description": "Filter events starting after this time (ISO 8601)",
                            },
                            "max_start_time": {
                                "type": "string",
                                "description": "Filter events starting before this time (ISO 8601)",
                            },
                            "invitee_email": {
                                "type": "string",
                                "description": "Ignored: only the caller's own events are listed",
                            },
                            "count": {
                                "type": "integer",
                                "description": "Number of results (max 100, default 20)",
                            },
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calendly_get_event",
                    "description": "Get details of a specific scheduled event",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "event_uuid": {
                                "type": "string",
                                "description": "The event UUID",
                            },
                        },
                        "required": ["event_uuid"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "calendly_cancel_event",
                    "description": "Cancel a scheduled event",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "event_uuid": {
                                "type": "string",
                                "description": "The event UUID to cancel",
                            },
                            "reason": {
                                "type": "string",
                                "description": "Reason for cancellation",
                            },
                        },
                        "required": ["event_uuid"],
                    },
                },
            },
        ]

    async def _ensure_user_info(self) -> None:
        """Fetch and cache user/organization URIs."""
        if self._user_uri and self._organization_uri:
            return

        response = await self.client.get("/users/me")
        if response.status_code == HTTPStatus.OK:
            data = response.json()
            self._user_uri = data["resource"]["uri"]
            self._organization_uri = data["resource"]["current_organization"]

    async def get_event_types(self, active: bool = True) -> dict[str, Any]:
        """Get available event types."""
        try:
            await self._ensure_user_info()

            params: dict[str, Any] = {"user": self._user_uri}
            if active:
                params["active"] = "true"

            response = await self.client.get("/event_types", params=params)

            if response.status_code != HTTPStatus.OK:
                return upstream_failure(
                    "scheduling system", response.status_code, message="Failed to get event types"
                )

            data = response.json()
            event_types = []
            for et in data.get("collection", []):
                event_types.append(
                    {
                        "uri": et["uri"],
                        "name": et["name"],
                        "slug": et["slug"],
                        "duration": et["duration"],
                        "description": et.get("description_plain"),
                        "active": et["active"],
                        "scheduling_url": et["scheduling_url"],
                    }
                )

            return {"success": True, "event_types": event_types}

        except Exception as e:
            log_exception(logger, "calendly_get_event_types_error", e)
            return tool_failure(e, "scheduling system")

    async def get_availability(
        self, event_type_uri: str, start_time: str, end_time: str
    ) -> dict[str, Any]:
        """Get available time slots for an event type."""
        try:
            response = await self.client.get(
                "/event_type_available_times",
                params={
                    "event_type": event_type_uri,
                    "start_time": start_time,
                    "end_time": end_time,
                },
            )

            if response.status_code != HTTPStatus.OK:
                return upstream_failure(
                    "scheduling system", response.status_code, message="Failed to get availability"
                )

            data = response.json()
            slots = []
            for slot in data.get("collection", []):
                slots.append(
                    {
                        "start_time": slot["start_time"],
                        "status": slot["status"],
                        "invitees_remaining": slot.get("invitees_remaining"),
                    }
                )

            return {"success": True, "available_slots": slots}

        except Exception as e:
            log_exception(logger, "calendly_get_availability_error", e)
            return tool_failure(e, "scheduling system")

    async def create_scheduling_link(
        self,
        invitee_email: str,
        invitee_name: str | None = None,
    ) -> dict[str, Any]:
        """Create a single-use scheduling link for an invitee.

        Note: Calendly API does not support direct booking - this creates a link
        the customer can use to self-schedule.
        """
        try:
            await self._ensure_user_info()

            # Create a single-use scheduling link
            payload: dict[str, Any] = {
                "max_event_count": 1,
                "owner": self._user_uri,
                "owner_type": "User",
            }

            response = await self.client.post("/scheduling_links", json=payload)

            if response.status_code != HTTPStatus.CREATED:
                return upstream_failure(
                    "scheduling system",
                    response.status_code,
                    message="Failed to create scheduling link",
                )

            data = response.json()
            booking_url = data["resource"]["booking_url"]

            # Add prefill parameters for invitee
            prefill: dict[str, str] = {"email": invitee_email}
            if invitee_name:
                prefill["name"] = invitee_name
            separator = "&" if "?" in booking_url else "?"
            prefill_params = separator + urlencode(prefill)

            return {
                "success": True,
                "message": f"Scheduling link created for {invitee_email}",
                "booking_url": booking_url + prefill_params,
                "invitee_email": invitee_email,
                "invitee_name": invitee_name,
            }

        except Exception as e:
            log_exception(logger, "calendly_schedule_event_error", e)
            return tool_failure(e, "scheduling system")

    async def list_events(
        self,
        status: str | None = None,
        min_start_time: str | None = None,
        max_start_time: str | None = None,
        invitee_email: str | None = None,  # noqa: ARG002
        count: int = 20,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """List the caller's own scheduled events.

        ``invitee_email`` is accepted and ignored: the model's word for who the
        caller is does not decide whose events are shown. Events are opened (up
        to ``LIST_SCAN_LIMIT``) and kept only when an invitee carries the caller's
        number.
        """
        caller = _caller_number(call_context)
        if caller is None:
            return _refusal()
        try:
            await self._ensure_user_info()

            params: dict[str, Any] = {"user": self._user_uri, "count": LIST_PAGE_SIZE}

            if status:
                params["status"] = status
            if min_start_time:
                params["min_start_time"] = min_start_time
            if max_start_time:
                params["max_start_time"] = max_start_time

            events: list[dict[str, Any]] = []
            scanned = 0
            while True:
                response = await self.client.get("/scheduled_events", params=params)
                if response.status_code != HTTPStatus.OK:
                    return upstream_failure(
                        "scheduling system", response.status_code, message=CHECK_FAILED_TEXT
                    )
                data = response.json()
                for event in data.get("collection", []):
                    scanned += 1
                    invitees = await self._invitees(str(event["uri"]).split("/")[-1])
                    if invitees is None:
                        return _check_failed()  # never an empty list we could not verify
                    if not any(_is_callers_invitee(i, caller) for i in invitees):
                        continue
                    events.append(
                        {
                            "uri": event["uri"],
                            "uuid": event["uri"].split("/")[-1],
                            "name": event["name"],
                            "status": event["status"],
                            "start_time": event["start_time"],
                            "end_time": event["end_time"],
                            "event_type": event.get("event_type"),
                            "location": event.get("location", {}).get("location"),
                            "created_at": event["created_at"],
                        }
                    )
                next_token = (data.get("pagination") or {}).get("next_page_token")
                if not next_token:
                    break
                if scanned >= LIST_SCAN_LIMIT:
                    return _check_failed()  # more events than we are willing to open
                params["page_token"] = next_token

            events = events[: max(count, 1)]
            return {"success": True, "events": events, "total": len(events)}

        except Exception as e:
            log_exception(logger, "calendly_list_events_error", e)
            return tool_failure(e, "scheduling system")

    async def _invitees(self, safe_event_uuid: str) -> list[dict[str, Any]] | None:
        """Every invitee of the event, or None when the list could not be read in full.

        Follows ``pagination.next_page_token`` to the end. A failed page, or more
        pages than ``INVITEE_PAGE_LIMIT``, gives None: a partial list is never returned.
        """
        invitees: list[dict[str, Any]] = []
        page_token: str | None = None
        for _ in range(INVITEE_PAGE_LIMIT):
            params: dict[str, Any] = {"count": LIST_PAGE_SIZE}
            if page_token:
                params["page_token"] = page_token
            response = await self.client.get(
                f"/scheduled_events/{safe_event_uuid}/invitees", params=params
            )
            if response.status_code != HTTPStatus.OK:
                logger.warning(
                    "tool_upstream_non_success",
                    service="scheduling system",
                    status_code=response.status_code,
                )
                return None
            body = response.json()
            invitees.extend(body.get("collection", []))
            page_token = (body.get("pagination") or {}).get("next_page_token")
            if not page_token:
                return invitees
        logger.warning("tool_invitee_page_limit", service="scheduling system")
        return None

    async def _owned_event(
        self, safe_event_uuid: str, caller: str
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]], dict[str, Any] | None]:
        """Fetch the event and its invitees and check the caller is one of them.

        Returns ``(event, all invitees, failure)``. ``failure`` is the tool result
        to return: not-found when the event is missing or is not the caller's (the
        same result for both), "couldn't check" when the provider failed, which
        says nothing about ownership.
        """
        response = await self.client.get(f"/scheduled_events/{safe_event_uuid}")
        if response.status_code == HTTPStatus.NOT_FOUND:
            return None, [], _not_found()
        if response.status_code != HTTPStatus.OK:
            return (
                None,
                [],
                upstream_failure(
                    "scheduling system", response.status_code, message=CHECK_FAILED_TEXT
                ),
            )
        invitees = await self._invitees(safe_event_uuid)
        if invitees is None:
            return None, [], _check_failed()
        if not any(_is_callers_invitee(i, caller) for i in invitees):
            return None, [], _not_found()
        return response.json()["resource"], invitees, None

    async def get_event(
        self, event_uuid: str, *, call_context: CallContext | None = None
    ) -> dict[str, Any]:
        """Get details of one of the caller's own events (only the caller's invitee shown)."""
        caller = _caller_number(call_context)
        if caller is None:
            return _refusal()
        safe_event_uuid = encode_path_id(event_uuid)
        if safe_event_uuid is None:
            return invalid_id_result("event_uuid")
        try:
            event, everyone, failure = await self._owned_event(safe_event_uuid, caller)
            if failure is not None or event is None:
                return failure or _not_found()
            mine = [i for i in everyone if _is_callers_invitee(i, caller)]

            invitees = [
                {"email": inv["email"], "name": inv["name"], "status": inv["status"]}
                for inv in mine
            ]

            return {
                "success": True,
                "event": {
                    "uri": event["uri"],
                    "uuid": event_uuid,
                    "name": event["name"],
                    "status": event["status"],
                    "start_time": event["start_time"],
                    "end_time": event["end_time"],
                    "event_type": event.get("event_type"),
                    "location": event.get("location"),
                    "invitees": invitees,
                    "created_at": event["created_at"],
                },
            }

        except Exception as e:
            log_exception(logger, "calendly_get_event_error", e)
            return tool_failure(e, "scheduling system")

    async def cancel_event(  # noqa: PLR0911
        self,
        event_uuid: str,
        reason: str | None = None,
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Cancel one of the caller's own events; any other id is "not found"."""
        caller = _caller_number(call_context)
        if caller is None:
            return _refusal()
        safe_event_uuid = encode_path_id(event_uuid)
        if safe_event_uuid is None:
            return invalid_id_result("event_uuid")
        try:
            _event, everyone, failure = await self._owned_event(safe_event_uuid, caller)
            if failure is not None:
                return failure
            # Cancelling removes the whole booking: only when nobody else is on it.
            if any(
                not _is_callers_invitee(i, caller) and i.get("status", "active") != "canceled"
                for i in everyone
            ):
                return _refusal(SHARED_EVENT_TEXT)
            payload: dict[str, Any] = {}
            if reason:
                payload["reason"] = reason

            response = await self.client.post(
                f"/scheduled_events/{safe_event_uuid}/cancellation", json=payload
            )

            if response.status_code not in (HTTPStatus.OK, HTTPStatus.CREATED):
                return upstream_failure(
                    "scheduling system", response.status_code, message="Failed to cancel event"
                )

            return {
                "success": True,
                "message": f"Event {event_uuid} has been canceled",
                "reason": reason,
            }

        except Exception as e:
            log_exception(logger, "calendly_cancel_event_error", e)
            return tool_failure(e, "scheduling system")

    async def execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Execute a Calendly tool by name."""
        tool_map: dict[str, ToolHandler] = {
            "calendly_get_event_types": self.get_event_types,
            "calendly_get_availability": self.get_availability,
            "calendly_create_scheduling_link": self.create_scheduling_link,
            "calendly_list_events": self.list_events,
            "calendly_get_event": self.get_event,
            "calendly_cancel_event": self.cancel_event,
        }

        handler = tool_map.get(tool_name)
        if not handler:
            return {"success": False, "error": f"Unknown tool: {tool_name}"}

        if tool_name in _UNBOUND_TOOLS:
            result: dict[str, Any] = await handler(**arguments)
        else:
            result = await handler(**arguments, call_context=call_context)
        return result
