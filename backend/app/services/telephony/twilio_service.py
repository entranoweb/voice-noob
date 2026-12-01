"""Twilio telephony service implementation."""

import asyncio
from collections.abc import Callable
from typing import TypeVar

import httpx
import requests
import structlog
from twilio.base.exceptions import TwilioRestException
from twilio.http.http_client import TwilioHttpClient
from twilio.rest import Client
from twilio.twiml.voice_response import Connect, VoiceResponse

from app.core.config import settings
from app.core.log_redaction import log_exception, redact_phone
from app.services.telephony.base import (
    CallDirection,
    CallInfo,
    CallStatus,
    PhoneNumber,
    TelephonyProvider,
)

logger = structlog.get_logger()

_T = TypeVar("_T")


class TwilioTimeoutError(Exception):
    """A Twilio request timed out.

    ``ambiguous`` is True when the request may already have reached Twilio (a read
    timeout), so the call, purchase or change may still have happened. It is False
    when the connection was never made, so nothing happened.
    """

    def __init__(self, action: str, *, ambiguous: bool):
        self.action = action
        self.ambiguous = ambiguous
        if ambiguous:
            message = (
                f"Twilio did not answer in time while trying to {action}. "
                "The request may have been sent and may still take effect: check "
                "with Twilio before trying again."
            )
        else:
            message = (
                f"Could not reach Twilio in time to {action}. The request was not "
                "sent, so nothing happened; it is safe to try again."
            )
        super().__init__(message)


def is_ambiguous_send_failure(exc: BaseException) -> bool:
    """True when a failed request may still have taken effect at Twilio.

    A read timeout, a gateway error (502/503/504) or a connection cut after the
    request went out all leave the outcome unknown; redoing the action could do it
    twice. A connect timeout (nothing was sent) and a definite API error are not.
    """
    if isinstance(exc, TwilioTimeoutError):
        return exc.ambiguous
    if isinstance(exc, TwilioRestException):
        return exc.status in (502, 503, 504)
    # Telnyx speaks httpx. After the request was written, a timeout, a cut
    # connection or a gateway error leaves the outcome unknown; ConnectTimeout,
    # ConnectError and PoolTimeout mean nothing was sent.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in (502, 503, 504)
    if isinstance(
        exc,
        httpx.ReadTimeout
        | httpx.WriteTimeout
        | httpx.ReadError
        | httpx.WriteError
        | httpx.RemoteProtocolError,
    ):
        return True
    return isinstance(
        exc, requests.exceptions.ConnectionError | requests.exceptions.ChunkedEncodingError
    )


class TwilioService(TelephonyProvider):
    """Twilio telephony service for voice calls and phone number management."""

    def __init__(self, account_sid: str, auth_token: str):
        """Initialize Twilio client.

        Args:
            account_sid: Twilio Account SID
            auth_token: Twilio Auth Token
        """
        self.account_sid = account_sid
        self.auth_token = auth_token
        # The SDK is synchronous. Every call goes through ``_run`` (a worker thread),
        # and the HTTP client carries an explicit connect/read timeout: ``requests``
        # applies one number to each, so a hung request cannot hold a thread forever.
        self.client = Client(
            account_sid,
            auth_token,
            http_client=TwilioHttpClient(timeout=settings.TWILIO_TIMEOUT),
        )
        self.logger = logger.bind(provider="twilio")

    async def _run(self, action: str, fn: Callable[[], _T]) -> _T:
        """Run one blocking SDK call off the event loop.

        A timeout becomes ``TwilioTimeoutError``. A connect timeout means nothing
        was sent; any other timeout may have come after Twilio got the request.
        """
        try:
            return await asyncio.to_thread(fn)
        except requests.exceptions.ConnectTimeout as e:
            raise TwilioTimeoutError(action, ambiguous=False) from e
        except requests.exceptions.Timeout as e:
            raise TwilioTimeoutError(action, ambiguous=True) from e

    async def initiate_call(
        self,
        to_number: str,
        from_number: str,
        webhook_url: str,
        agent_id: str | None = None,
    ) -> CallInfo:
        """Initiate an outbound call via Twilio.

        Args:
            to_number: Destination phone number (E.164 format)
            from_number: Source phone number (E.164 format)
            webhook_url: URL for TwiML instructions when call connects
            agent_id: Optional agent ID for context

        Returns:
            CallInfo with call details
        """
        self.logger.info(
            "initiating_call",
            to=redact_phone(to_number),
            from_=redact_phone(from_number),
            webhook_url=webhook_url,
            agent_id=agent_id,
        )

        # Build callback URLs
        status_callback = webhook_url.replace("/answer", "/status")

        call = await self._run(
            "place the call",
            lambda: self.client.calls.create(
                to=to_number,
                from_=from_number,
                url=webhook_url,
                status_callback=status_callback,
                status_callback_event=["initiated", "ringing", "answered", "completed"],
                status_callback_method="POST",
            ),
        )

        self.logger.info("call_initiated", call_sid=call.sid)

        return CallInfo(
            call_id=call.sid,
            call_control_id=call.sid,
            from_number=from_number,
            to_number=to_number,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.INITIATED,
            agent_id=agent_id,
        )

    async def hangup_call(self, call_id: str) -> bool:
        """Hang up an active Twilio call.

        Args:
            call_id: Twilio Call SID

        Returns:
            True if successful
        """
        self.logger.info("hanging_up_call", call_sid=call_id)

        try:
            await self._run(
                "hang up the call",
                lambda: self.client.calls(call_id).update(status="completed"),
            )
            return True
        except TwilioTimeoutError:
            raise  # False would say "did not happen"; a read timeout cannot say that
        except Exception as e:
            log_exception(self.logger, "hangup_failed", e, call_sid=call_id)
            return False

    async def list_phone_numbers(self) -> list[PhoneNumber]:
        """List all Twilio phone numbers.

        Returns:
            List of PhoneNumber objects
        """
        self.logger.info("listing_phone_numbers")

        incoming = await self._run("list phone numbers", self.client.incoming_phone_numbers.list)
        numbers = []
        for number in incoming:
            numbers.append(
                PhoneNumber(
                    id=number.sid,
                    phone_number=number.phone_number,
                    friendly_name=number.friendly_name,
                    provider="twilio",
                    capabilities={
                        "voice": number.capabilities.get("voice", False),
                        "sms": number.capabilities.get("sms", False),
                        "mms": number.capabilities.get("mms", False),
                    },
                )
            )

        self.logger.info("phone_numbers_listed", count=len(numbers))
        return numbers

    async def search_phone_numbers(
        self,
        country: str = "US",
        area_code: str | None = None,
        contains: str | None = None,
        limit: int = 10,
    ) -> list[PhoneNumber]:
        """Search for available Twilio phone numbers.

        Args:
            country: Country code (e.g., "US")
            area_code: Area code filter
            contains: Pattern to match
            limit: Maximum results

        Returns:
            List of available PhoneNumber objects
        """
        self.logger.info(
            "searching_phone_numbers",
            country=country,
            area_code=area_code,
            contains=contains,
        )

        # Build search parameters
        params: dict[str, str | int | bool] = {
            "voice_enabled": True,
            "limit": limit,
        }
        if area_code:
            params["area_code"] = area_code
        if contains:
            params["contains"] = contains

        numbers = []
        available = await self._run(
            "search phone numbers",
            lambda: self.client.available_phone_numbers(country).local.list(**params),
        )

        for number in available:
            numbers.append(
                PhoneNumber(
                    id="",  # Not purchased yet
                    phone_number=number.phone_number,
                    friendly_name=number.friendly_name,
                    provider="twilio",
                    capabilities={
                        "voice": number.capabilities.get("voice", False),
                        "sms": number.capabilities.get("sms", False),
                        "mms": number.capabilities.get("mms", False),
                    },
                )
            )

        self.logger.info("phone_numbers_found", count=len(numbers))
        return numbers

    async def purchase_phone_number(self, phone_number: str) -> PhoneNumber:
        """Purchase a Twilio phone number.

        Args:
            phone_number: Phone number to purchase (E.164 format)

        Returns:
            Purchased PhoneNumber object
        """
        self.logger.info("purchasing_phone_number", phone_number=redact_phone(phone_number))

        number = await self._run(
            "purchase the phone number",
            lambda: self.client.incoming_phone_numbers.create(phone_number=phone_number),
        )

        self.logger.info("phone_number_purchased", sid=number.sid)

        return PhoneNumber(
            id=number.sid,
            phone_number=number.phone_number,
            friendly_name=number.friendly_name,
            provider="twilio",
            capabilities={
                "voice": number.capabilities.get("voice", False),
                "sms": number.capabilities.get("sms", False),
                "mms": number.capabilities.get("mms", False),
            },
        )

    async def release_phone_number(self, phone_number_id: str) -> bool:
        """Release a Twilio phone number.

        Args:
            phone_number_id: Phone number SID to release

        Returns:
            True if successful
        """
        self.logger.info("releasing_phone_number", sid=phone_number_id)

        try:
            await self._run(
                "release the phone number",
                lambda: self.client.incoming_phone_numbers(phone_number_id).delete(),
            )
            return True
        except TwilioTimeoutError:
            raise
        except Exception as e:
            log_exception(self.logger, "release_failed", e, sid=phone_number_id)
            return False

    async def configure_phone_number_webhook(
        self,
        phone_number_id: str,
        voice_url: str,
        status_callback_url: str | None = None,
    ) -> bool:
        """Configure webhook URLs for a phone number.

        Args:
            phone_number_id: Phone number SID
            voice_url: URL for incoming call webhooks
            status_callback_url: URL for status callbacks

        Returns:
            True if successful
        """
        self.logger.info(
            "configuring_webhook",
            sid=phone_number_id,
            voice_url=voice_url,
        )

        try:
            update_params: dict[str, str] = {
                "voice_url": voice_url,
                "voice_method": "POST",
            }
            if status_callback_url:
                update_params["status_callback"] = status_callback_url
                update_params["status_callback_method"] = "POST"

            await self._run(
                "configure the phone number webhook",
                lambda: self.client.incoming_phone_numbers(phone_number_id).update(**update_params),
            )
            return True
        except TwilioTimeoutError:
            raise
        except Exception as e:
            log_exception(self.logger, "webhook_config_failed", e, sid=phone_number_id)
            return False

    def generate_answer_response(
        self,
        websocket_url: str,
        agent_id: str | None = None,
        *,
        stream_token: str | None = None,
    ) -> str:
        """Generate TwiML response to answer a call and stream to WebSocket.

        The stream token travels as a ``<Parameter>``, not in the URL: Twilio
        drops query parameters from a ``<Stream>`` URL and delivers custom
        values in the start frame's ``customParameters`` instead. The media
        socket reads it from there and admits nobody without it.

        Args:
            websocket_url: WebSocket URL for media streaming
            agent_id: Optional agent ID for context
            stream_token: Signed token admitting this call's stream

        Returns:
            TwiML response string
        """
        response = VoiceResponse()

        # Connect to WebSocket for media streaming
        connect = Connect()
        stream = connect.stream(url=websocket_url)

        # Add custom parameters to the stream
        if agent_id:
            stream.parameter(name="agent_id", value=agent_id)
        if stream_token:
            stream.parameter(name="token", value=stream_token)

        response.append(connect)

        return str(response)

    def generate_gather_response(
        self,
        message: str,
        action_url: str,
        num_digits: int = 1,
        timeout: int = 5,
    ) -> str:
        """Generate TwiML response to gather DTMF input.

        Args:
            message: Message to speak before gathering
            action_url: URL to send gathered digits to
            num_digits: Number of digits to gather
            timeout: Timeout in seconds

        Returns:
            TwiML response string
        """
        response = VoiceResponse()
        gather = response.gather(
            num_digits=num_digits,
            action=action_url,
            method="POST",
            timeout=timeout,
        )
        gather.say(message)
        return str(response)

    async def get_call_info(self, call_sid: str) -> CallInfo | None:
        """Get information about a call.

        Args:
            call_sid: Twilio Call SID

        Returns:
            CallInfo or None if not found
        """
        try:
            call = await self._run("fetch the call", lambda: self.client.calls(call_sid).fetch())

            # Map Twilio status to our CallStatus
            status_map = {
                "queued": CallStatus.INITIATED,
                "ringing": CallStatus.RINGING,
                "in-progress": CallStatus.IN_PROGRESS,
                "completed": CallStatus.COMPLETED,
                "busy": CallStatus.BUSY,
                "failed": CallStatus.FAILED,
                "no-answer": CallStatus.NO_ANSWER,
                "canceled": CallStatus.CANCELED,
            }

            return CallInfo(
                call_id=call.sid,
                call_control_id=call.sid,
                from_number=call.from_formatted or call.from_,
                to_number=call.to_formatted or call.to,
                direction=CallDirection.INBOUND
                if call.direction == "inbound"
                else CallDirection.OUTBOUND,
                status=status_map.get(call.status, CallStatus.INITIATED),
                duration_seconds=int(call.duration) if call.duration else 0,
            )
        except TwilioTimeoutError:
            raise
        except Exception as e:
            log_exception(self.logger, "get_call_info_failed", e, call_sid=call_sid)
            return None
