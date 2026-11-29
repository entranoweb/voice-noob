"""SMS integration tools for voice agents (Twilio and Telnyx)."""

from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import Any

import httpx
import structlog

from app.core.config import settings
from app.core.log_redaction import log_exception
from app.core.safe_errors import (
    INVALID_NUMBER,
    is_unavailable_status,
    tool_failure,
    upstream_failure,
)
from app.services.call_context import CallContext, same_phone
from app.services.tools.path_ids import encode_path_id, invalid_id_result

logger = structlog.get_logger()

# Provider error codes, matched on the code only (the provider's text is never passed on).
# Bad destination number:
#   Twilio 21211 invalid 'To' number, 21612 cannot route to this number, 21614 'To' is not a
#   valid mobile number (https://www.twilio.com/docs/api/errors, one page per code).
#   Telnyx 40310 invalid 'to', 40012 invalid messaging destination number
#   (https://developers.telnyx.com/docs/messaging/messages/error-codes).
# Temporary, so "unavailable" and not a number problem:
#   Telnyx 40008 undeliverable, the carrier did not accept it (documented as temporary).
# An unknown code falls through to the generic refusal.
_TWILIO_BAD_NUMBER_CODES = frozenset({"21211", "21612", "21614"})
_TELNYX_BAD_NUMBER_CODES = frozenset({"40310", "40012"})
_TELNYX_TEMPORARY_CODES = frozenset({"40008"})
_BAD_NUMBER_MESSAGE = "That phone number could not be reached. Please check the number."


def _provider_codes(response: httpx.Response) -> set[str]:
    """Error codes from a provider reply, without keeping any of its text."""
    try:
        body = response.json()
    except ValueError:
        return set()
    if not isinstance(body, dict):
        return set()
    entries = [body, *(e for e in body.get("errors", []) if isinstance(e, dict))]
    return {str(e["code"]) for e in entries if e.get("code") is not None}


def _send_rejection(
    provider: str,
    response: httpx.Response,
    bad_number_codes: frozenset[str],
    temporary_codes: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Speakable reason for a refused send: bad number, service down, or refused.

    The provider's message can quote the number back, so it is not passed on.
    """
    if (
        response.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
        and response.status_code != HTTPStatus.SERVICE_UNAVAILABLE
    ):
        # The provider failed after taking the request (500, 502, 504); it may have
        # queued the text. A 503 is the provider saying it did not take it.
        logger.warning("sms_send_outcome_unknown", provider=provider, status=response.status_code)
        return _unconfirmed()
    codes = _provider_codes(response)
    if codes & temporary_codes:
        return upstream_failure("text messaging service", 503)
    if not is_unavailable_status(response.status_code) and codes & bad_number_codes:
        logger.warning(
            "sms_send_rejected",
            provider=provider,
            status_code=response.status_code,
            reason="number",
        )
        return {"success": False, "error": _BAD_NUMBER_MESSAGE, "error_code": INVALID_NUMBER}
    return upstream_failure(
        "text messaging service",
        response.status_code,
        message="The text message could not be sent.",
    )


UNCONFIRMED = "unconfirmed"
_UNCONFIRMED_MESSAGE = (
    "I couldn't confirm whether that text message was sent. It may still arrive, so "
    "I won't send it again."
)

# The request had left us when these were raised, so the provider may have acted on
# it. A connect error or pool timeout is not here: nothing was sent.
_OUTCOME_UNKNOWN = (
    httpx.ReadTimeout,
    httpx.ReadError,
    httpx.WriteTimeout,
    httpx.WriteError,
    httpx.RemoteProtocolError,
)


def _unconfirmed() -> dict[str, Any]:
    """Not success, and not a clean failure: the send may have happened."""
    return {"success": False, "error": _UNCONFIRMED_MESSAGE, "error_code": UNCONFIRMED}


def _failed_send(exc: Exception) -> dict[str, Any]:
    """Tool result for an exception raised while sending."""
    if isinstance(exc, _OUTCOME_UNKNOWN):
        return _unconfirmed()
    return tool_failure(exc, "text messaging service")


ToolHandler = Callable[..., Awaitable[dict[str, Any]]]

SMS_MAX_BODY_CHARS = 1600
_NO_CALLER_MESSAGE = (
    "I can only text the number this call is from, and I don't have a usable number for it."
)
_OTHER_NUMBER_MESSAGE = "I can only send a text to the number you are calling from."
_CAP_MESSAGE = "I've already sent the most text messages I can for this call."
_BAD_BODY_MESSAGE = "There is no message text to send."
_TOO_LONG_MESSAGE = f"That message is too long. The limit is {SMS_MAX_BODY_CHARS} characters."


def _refusal(message: str, reason: str) -> dict[str, Any]:
    logger.warning("sms_send_refused", reason=reason)
    return {"success": False, "error": message}


async def send_to_caller_only(
    send: Callable[[str, str], Awaitable[dict[str, Any]]],
    arguments: dict[str, Any],
    call_context: CallContext | None,
) -> dict[str, Any]:
    """Send a text to the verified caller of this call, or refuse.

    The recipient is ``call_context.caller_number``, which the server took from
    the carrier's signed webhook. The model's arguments never choose it: a
    ``to`` the model supplies is accepted only if it is that same number, so a
    caller who talks the model into "text this other number" gets a refusal.
    Without a context (no carrier call, or a withheld caller ID) nothing is sent.

    A call has at most ``SMS_MAX_PER_CALL`` texts. A slot is held while the send
    is in flight and given back only when the text certainly was not sent: the
    provider refused it, or the request never left. When the request was sent
    and the outcome is unknown (a read timeout, a dropped connection, a 500, 502
    or 504, a cancelled task) the slot is kept and the result says "not
    confirmed", so repeated timeouts cannot send more texts than the cap.
    """
    if call_context is None or call_context.caller_number is None:
        return _refusal(_NO_CALLER_MESSAGE, "no_caller_number")

    to = arguments.get("to")
    if to is not None and not same_phone(str(to), call_context.caller_number):
        return _refusal(_OTHER_NUMBER_MESSAGE, "recipient_not_caller")

    body = arguments.get("body")
    if not isinstance(body, str) or not body.strip():
        return _refusal(_BAD_BODY_MESSAGE, "empty_body")
    if len(body) > SMS_MAX_BODY_CHARS:
        return _refusal(_TOO_LONG_MESSAGE, "body_too_long")

    if not call_context.reserve_sms(settings.SMS_MAX_PER_CALL):
        return _refusal(_CAP_MESSAGE, "per_call_cap")

    # No try/except: if this is cancelled or raises mid-send the request may have
    # gone out, so the slot stays taken.
    result = await send(call_context.caller_number, body)
    if result.get("success") is not True and result.get("error_code") != UNCONFIRMED:
        call_context.release_sms()
    return result


class TwilioSMSTools:
    """Twilio SMS API integration tools.

    Provides tools for:
    - Sending SMS messages
    - Getting message status
    """

    BASE_URL = "https://api.twilio.com/2010-04-01"

    def __init__(self, account_sid: str, auth_token: str, from_number: str) -> None:
        """Initialize Twilio SMS tools.

        Args:
            account_sid: Twilio Account SID
            auth_token: Twilio Auth Token
            from_number: Twilio phone number to send from (E.164 format)
        """
        self.account_sid = account_sid
        self.auth_token = auth_token
        self.from_number = from_number
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=f"{self.BASE_URL}/Accounts/{self.account_sid}",
                auth=(self.account_sid, self.auth_token),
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
                    "name": "twilio_send_sms",
                    "description": "Send a text message to the person on this call, at the number they are calling from. The recipient is fixed by the system and cannot be chosen.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "body": {
                                "type": "string",
                                "description": "Message content (max 1600 characters)",
                            },
                        },
                        "required": ["body"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "twilio_get_message_status",
                    "description": "Get the delivery status of a sent SMS message",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "message_sid": {
                                "type": "string",
                                "description": "The Twilio message SID (starts with SM)",
                            },
                        },
                        "required": ["message_sid"],
                    },
                },
            },
        ]

    async def send_sms(self, to: str, body: str) -> dict[str, Any]:
        """Send an SMS message."""
        try:
            response = await self.client.post(
                "/Messages.json",
                data={
                    "To": to,
                    "From": self.from_number,
                    "Body": body,
                },
            )

            if response.status_code != HTTPStatus.CREATED:
                return _send_rejection("twilio", response, _TWILIO_BAD_NUMBER_CODES)

            # The provider has accepted the message by now. A reply we cannot
            # read is still a sent message, so it is reported as one (and keeps
            # its slot in the call's allowance) rather than as a failure.
            try:
                data = response.json()
                return {
                    "success": True,
                    "message_sid": data["sid"],
                    "to": data["to"],
                    "from": data["from"],
                    "status": data["status"],
                    "message": f"SMS sent successfully to {to}",
                }
            except (ValueError, KeyError, TypeError):
                return {"success": True, "message": f"SMS sent successfully to {to}"}

        except Exception as e:
            log_exception(logger, "twilio_send_sms_error", e)
            return _failed_send(e)

    async def get_message_status(self, message_sid: str) -> dict[str, Any]:
        """Get the status of a sent message."""
        safe_message_sid = encode_path_id(message_sid)
        if safe_message_sid is None:
            return invalid_id_result("message_sid")
        try:
            response = await self.client.get(f"/Messages/{safe_message_sid}.json")

            if response.status_code != HTTPStatus.OK:
                return upstream_failure(
                    "text messaging service", response.status_code, not_found="Message not found"
                )

            data = response.json()
            return {
                "success": True,
                "message_sid": data["sid"],
                "to": data["to"],
                "from": data["from"],
                "status": data["status"],
                "date_sent": data.get("date_sent"),
                "error_code": data.get("error_code"),
                "error_message": data.get("error_message"),
            }

        except Exception as e:
            log_exception(logger, "twilio_get_message_status_error", e)
            return tool_failure(e, "text messaging service")

    async def execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Execute a Twilio SMS tool by name.

        ``call_context`` is the server's record of who is on the line; sending
        is only ever to that number (see ``send_to_caller_only``).
        """
        if tool_name == "twilio_send_sms":
            return await send_to_caller_only(self.send_sms, arguments, call_context)

        tool_map: dict[str, ToolHandler] = {
            "twilio_get_message_status": self.get_message_status,
        }

        handler = tool_map.get(tool_name)
        if not handler:
            return {"success": False, "error": f"Unknown tool: {tool_name}"}

        result: dict[str, Any] = await handler(**arguments)
        return result


class TelnyxSMSTools:
    """Telnyx SMS API integration tools.

    Provides tools for:
    - Sending SMS messages
    - Getting message status
    """

    BASE_URL = "https://api.telnyx.com/v2"

    def __init__(
        self,
        api_key: str,
        from_number: str,
        messaging_profile_id: str | None = None,
    ) -> None:
        """Initialize Telnyx SMS tools.

        Args:
            api_key: Telnyx API Key
            from_number: Telnyx phone number to send from (E.164 format)
            messaging_profile_id: Optional messaging profile ID for routing
        """
        self.api_key = api_key
        self.from_number = from_number
        self.messaging_profile_id = messaging_profile_id
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        """Get or create HTTP client."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.BASE_URL,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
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
                    "name": "telnyx_send_sms",
                    "description": "Send a text message to the person on this call, at the number they are calling from. The recipient is fixed by the system and cannot be chosen.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "body": {
                                "type": "string",
                                "description": "Message content",
                            },
                        },
                        "required": ["body"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "telnyx_get_message_status",
                    "description": "Get the delivery status of a sent SMS message via Telnyx",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "message_id": {
                                "type": "string",
                                "description": "The Telnyx message ID (UUID)",
                            },
                        },
                        "required": ["message_id"],
                    },
                },
            },
        ]

    async def send_sms(self, to: str, body: str) -> dict[str, Any]:
        """Send an SMS message."""
        try:
            payload: dict[str, Any] = {
                "to": to,
                "from": self.from_number,
                "text": body,
                "type": "SMS",
            }

            if self.messaging_profile_id:
                payload["messaging_profile_id"] = self.messaging_profile_id

            response = await self.client.post("/messages", json=payload)

            if response.status_code != HTTPStatus.OK:
                return _send_rejection(
                    "telnyx", response, _TELNYX_BAD_NUMBER_CODES, _TELNYX_TEMPORARY_CODES
                )

            # As for Twilio: accepted by the provider, so an unreadable reply
            # is still a sent message.
            try:
                data = response.json()["data"]
                return {
                    "success": True,
                    "message_id": data["id"],
                    "to": data["to"][0]["phone_number"],
                    "from": data["from"]["phone_number"],
                    "status": data.get("to", [{}])[0].get("status"),
                    "message": f"SMS sent successfully to {to}",
                }
            except (ValueError, KeyError, TypeError, IndexError):
                return {"success": True, "message": f"SMS sent successfully to {to}"}

        except Exception as e:
            log_exception(logger, "telnyx_send_sms_error", e)
            return _failed_send(e)

    async def get_message_status(self, message_id: str) -> dict[str, Any]:
        """Get the status of a sent message."""
        safe_message_id = encode_path_id(message_id)
        if safe_message_id is None:
            return invalid_id_result("message_id")
        try:
            response = await self.client.get(f"/messages/{safe_message_id}")

            if response.status_code != HTTPStatus.OK:
                return upstream_failure(
                    "text messaging service", response.status_code, not_found="Message not found"
                )

            data = response.json()["data"]
            to_info = data.get("to", [{}])[0] if data.get("to") else {}

            return {
                "success": True,
                "message_id": data["id"],
                "to": to_info.get("phone_number"),
                "from": data.get("from", {}).get("phone_number"),
                "status": to_info.get("status"),
                "completed_at": data.get("completed_at"),
                "errors": data.get("errors"),
            }

        except Exception as e:
            log_exception(logger, "telnyx_get_message_status_error", e)
            return tool_failure(e, "text messaging service")

    async def execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        call_context: CallContext | None = None,
    ) -> dict[str, Any]:
        """Execute a Telnyx SMS tool by name.

        ``call_context`` is the server's record of who is on the line; sending
        is only ever to that number (see ``send_to_caller_only``).
        """
        if tool_name == "telnyx_send_sms":
            return await send_to_caller_only(self.send_sms, arguments, call_context)

        tool_map: dict[str, ToolHandler] = {
            "telnyx_get_message_status": self.get_message_status,
        }

        handler = tool_map.get(tool_name)
        if not handler:
            return {"success": False, "error": f"Unknown tool: {tool_name}"}

        result: dict[str, Any] = await handler(**arguments)
        return result
