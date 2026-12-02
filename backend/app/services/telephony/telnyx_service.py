"""Telnyx telephony service implementation."""

from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx
import structlog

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


class TelnyxConfigError(RuntimeError):
    """A setting the Telnyx API needs is missing. The message names it."""


class HangupResult(StrEnum):
    """How a request to end a call at the carrier came out."""

    ENDED = "ended"
    ALREADY_ENDED = "already_ended"
    FAILED = "failed"


TEXML_APP_NAME = "voice-noob-inbound"


class TelnyxService(TelephonyProvider):
    """Telnyx telephony service for voice calls and phone number management."""

    def __init__(
        self,
        api_key: str,
        public_key: str | None = None,
        account_sid: str | None = None,
        texml_application_id: str | None = None,
    ):
        """Initialize Telnyx client.

        Args:
            api_key: Telnyx API Key
            public_key: Telnyx Public Key (for webhook verification)
            account_sid: Telnyx account UUID that owns the API key (outbound
                dialling only). Defaults to ``TELNYX_ACCOUNT_SID``.
            texml_application_id: TeXML application outbound calls run under
                (outbound dialling only). Defaults to ``TELNYX_TEXML_APPLICATION_ID``.
        """
        self.api_key = api_key
        self.public_key = public_key
        self.account_sid = account_sid
        self.texml_application_id = texml_application_id
        self.logger = logger.bind(provider="telnyx")
        self._http_client: httpx.AsyncClient | None = None

    @classmethod
    def from_user_settings(cls, user_settings: Any) -> "TelnyxService":
        """The service for a workspace's own Telnyx credentials.

        The workspace's account and application ids are used when set; each one
        falls back to the global setting on its own, at dial time.
        """
        return cls(
            api_key=user_settings.telnyx_api_key,
            public_key=user_settings.telnyx_public_key,
            account_sid=user_settings.telnyx_account_sid or None,
            texml_application_id=user_settings.telnyx_texml_application_id or None,
        )

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get or create HTTP client for TeXML API calls."""
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                base_url="https://api.telnyx.com/v2",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                timeout=30.0,
            )
        return self._http_client

    def _outbound_identity(self) -> tuple[str, str]:
        """The account and TeXML application an outbound dial needs, or raise."""
        account_sid = self.account_sid or settings.TELNYX_ACCOUNT_SID
        application_id = self.texml_application_id or settings.TELNYX_TEXML_APPLICATION_ID
        if not account_sid:
            raise TelnyxConfigError(
                "No Telnyx account id for outbound calls: set 'Telnyx Account SID' in this "
                "workspace's Settings, or TELNYX_ACCOUNT_SID in the environment. It is the "
                "UUID of the Telnyx account that owns the API key."
            )
        if not application_id:
            raise TelnyxConfigError(
                "No TeXML application for outbound calls: set 'Telnyx TeXML Application ID' "
                "in this workspace's Settings, or TELNYX_TEXML_APPLICATION_ID in the "
                "environment. It is the id of the TeXML application the call runs under."
            )
        return account_sid, application_id

    async def initiate_call(
        self,
        to_number: str,
        from_number: str,
        webhook_url: str,
        agent_id: str | None = None,
        status_callback_url: str | None = None,
    ) -> CallInfo:
        """Initiate an outbound call via the Telnyx TeXML REST API.

        ``POST /texml/Accounts/{account_sid}/Calls`` with ``To``, ``From`` and
        ``ApplicationSid`` required. The response (``InitiateCallResult``) holds
        only ``from``, ``to`` and ``status``: Telnyx returns no call id here, so
        the returned ``CallInfo`` carries none. The id arrives later as ``CallSid``
        on the first request Telnyx makes to ``webhook_url`` or the status callback.
        (https://developers.telnyx.com/api-reference/texml-rest-commands/initiate-an-outbound-call)

        Args:
            to_number: Destination phone number (E.164 format)
            from_number: Source phone number (E.164 format)
            webhook_url: URL Telnyx fetches TeXML from when the call is answered
            agent_id: Optional agent ID for context
            status_callback_url: Optional URL for call status events

        Returns:
            CallInfo with an empty ``call_id`` and no ``call_control_id``

        Raises:
            TelnyxConfigError: account or application id not configured
            httpx.HTTPStatusError: Telnyx refused the request
        """
        account_sid, application_id = self._outbound_identity()
        self.logger.info(
            "initiating_call",
            to=redact_phone(to_number),
            from_=redact_phone(from_number),
            webhook_url=webhook_url,
            agent_id=agent_id,
        )

        client = await self._get_http_client()

        payload: dict[str, str] = {
            "To": to_number,
            "From": from_number,
            "ApplicationSid": application_id,
            "Url": webhook_url,
            "UrlMethod": "POST",
        }
        if status_callback_url:
            payload["StatusCallback"] = status_callback_url
            payload["StatusCallbackMethod"] = "POST"

        response = await client.post(
            f"/texml/Accounts/{quote(account_sid, safe='')}/Calls", json=payload
        )
        response.raise_for_status()

        self.logger.info("call_initiated", carrier_status=response.json().get("status"))

        return CallInfo(
            call_id="",
            call_control_id=None,
            from_number=from_number,
            to_number=to_number,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.INITIATED,
            agent_id=agent_id,
        )

    async def end_texml_call(self, call_sid: str) -> HangupResult:
        """End a call we dialled, by TeXML call update with ``Status=completed``.

        ``POST /texml/Accounts/{account_sid}/Calls/{call_sid}`` (keys are
        CamelCase). This is the update that matches how ``initiate_call`` dials;
        ``hangup_call`` below is the Call Control action and addresses a
        different id. Never raises: the caller is tearing a call down and a
        failed hang-up must not stop that. The outcome is returned, logged, and
        counted. A 404 means the call is already gone, which is what was wanted.
        """
        try:
            account_sid, _ = self._outbound_identity()
        except TelnyxConfigError as e:
            log_exception(self.logger, "texml_hangup_not_configured", e)
            return HangupResult.FAILED
        try:
            client = await self._get_http_client()
            response = await client.post(
                f"/texml/Accounts/{quote(account_sid, safe='')}/Calls/{quote(call_sid, safe='')}",
                json={"Status": "completed"},
            )
            if response.status_code == httpx.codes.NOT_FOUND:
                self.logger.info("texml_hangup_call_already_gone")
                return HangupResult.ALREADY_ENDED
            response.raise_for_status()
        except Exception as e:
            log_exception(self.logger, "texml_hangup_failed", e)
            return HangupResult.FAILED
        self.logger.info("texml_hangup_sent")
        return HangupResult.ENDED

    async def hangup_call(self, call_id: str) -> bool:
        """Hang up an active Telnyx call.

        Args:
            call_id: Telnyx Call Control ID

        Returns:
            True if successful
        """
        self.logger.info("hanging_up_call", call_control_id=call_id)

        try:
            client = await self._get_http_client()
            response = await client.post(f"/calls/{call_id}/actions/hangup", json={})
            response.raise_for_status()
            return True
        except Exception:
            log_exception(self.logger, "hangup_failed", None, call_control_id=call_id)
            return False

    async def answer_call(self, call_control_id: str, webhook_url: str | None = None) -> bool:
        """Answer an incoming call.

        Args:
            call_control_id: Telnyx Call Control ID
            webhook_url: Optional webhook URL for call events

        Returns:
            True if successful
        """
        self.logger.info("answering_call", call_control_id=call_control_id)

        try:
            client = await self._get_http_client()
            payload: dict[str, str] = {}
            if webhook_url:
                payload["webhook_url"] = webhook_url

            response = await client.post(
                f"/calls/{call_control_id}/actions/answer",
                json=payload,
            )
            response.raise_for_status()
            return True
        except Exception:
            log_exception(self.logger, "answer_failed", None, call_control_id=call_control_id)
            return False

    async def stream_audio(
        self,
        call_control_id: str,
        stream_url: str,
        stream_track: str = "both_tracks",
    ) -> bool:
        """Start streaming audio to/from a WebSocket.

        Args:
            call_control_id: Telnyx Call Control ID
            stream_url: WebSocket URL for audio streaming
            stream_track: Which tracks to stream (inbound_track, outbound_track, both_tracks)

        Returns:
            True if successful
        """
        self.logger.info(
            "starting_stream",
            call_control_id=call_control_id,
            stream_url=stream_url,
        )

        try:
            client = await self._get_http_client()
            response = await client.post(
                f"/calls/{call_control_id}/actions/streaming_start",
                json={
                    "stream_url": stream_url,
                    "stream_track": stream_track,
                },
            )
            response.raise_for_status()
            return True
        except Exception as e:
            log_exception(self.logger, "stream_start_failed", e, call_control_id=call_control_id)
            return False

    async def list_phone_numbers(self) -> list[PhoneNumber]:
        """List all Telnyx phone numbers.

        Returns:
            List of PhoneNumber objects
        """
        self.logger.info("listing_phone_numbers")

        numbers = []
        client = await self._get_http_client()

        response = await client.get("/phone_numbers")
        response.raise_for_status()
        data = response.json()

        for number in data.get("data", []):
            numbers.append(
                PhoneNumber(
                    id=number.get("id", ""),
                    phone_number=number.get("phone_number", ""),
                    friendly_name=number.get("connection_name"),
                    provider="telnyx",
                    capabilities={
                        "voice": True,
                        "sms": number.get("messaging_profile_id") is not None,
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
        """Search for available Telnyx phone numbers.

        Args:
            country: Country code (e.g., "US")
            area_code: Area code filter (NPA)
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

        client = await self._get_http_client()

        params: dict[str, str | int | bool] = {
            "filter[country_code]": country,
            "filter[features]": "voice",
            "filter[limit]": limit,
        }
        if area_code:
            params["filter[national_destination_code]"] = area_code
        if contains:
            params["filter[phone_number][contains]"] = contains

        response = await client.get("/available_phone_numbers", params=params)
        response.raise_for_status()
        data = response.json()

        numbers = []
        for number in data.get("data", []):
            numbers.append(
                PhoneNumber(
                    id="",  # Not purchased yet
                    phone_number=number.get("phone_number", ""),
                    friendly_name=number.get("region_information", [{}])[0].get("region_name"),
                    provider="telnyx",
                    capabilities={
                        "voice": "voice" in number.get("features", []),
                        "sms": "sms" in number.get("features", []),
                    },
                )
            )

        self.logger.info("phone_numbers_found", count=len(numbers))
        return numbers

    async def purchase_phone_number(self, phone_number: str) -> PhoneNumber:
        """Purchase a Telnyx phone number.

        Args:
            phone_number: Phone number to purchase (E.164 format)

        Returns:
            Purchased PhoneNumber object
        """
        self.logger.info("purchasing_phone_number", phone_number=redact_phone(phone_number))

        client = await self._get_http_client()

        # Number orders are asynchronous. The ``id`` on the order's phone_numbers
        # entry identifies that line of the order, not the phone number resource
        # that /phone_numbers/{id} addresses, so it is looked up by number once
        # the order has produced one.
        response = await client.post(
            "/number_orders",
            json={
                "phone_numbers": [{"phone_number": phone_number}],
            },
        )
        response.raise_for_status()
        order = response.json().get("data", {})

        if order.get("status") == "failure":
            raise ValueError(f"Number order failed (status {order.get('status')})")
        if not order.get("phone_numbers"):
            raise ValueError("No phone number returned from order")

        lookup = await client.get("/phone_numbers", params={"filter[phone_number]": phone_number})
        lookup.raise_for_status()
        resource_id = ""
        for row in lookup.json().get("data", []):
            if row.get("phone_number") == phone_number:
                resource_id = str(row.get("id", ""))
                break

        self.logger.info(
            "phone_number_purchased",
            id=resource_id,
            order_status=order.get("status"),
            resource_ready=bool(resource_id),
        )

        return PhoneNumber(
            id=resource_id,
            phone_number=phone_number,
            friendly_name=None,
            provider="telnyx",
            capabilities={"voice": True, "sms": True},
        )

    async def release_phone_number(self, phone_number_id: str) -> bool:
        """Release a Telnyx phone number.

        Args:
            phone_number_id: Phone number ID to release

        Returns:
            True if successful
        """
        self.logger.info("releasing_phone_number", id=phone_number_id)

        try:
            client = await self._get_http_client()
            response = await client.delete(f"/phone_numbers/{phone_number_id}")
            response.raise_for_status()
            return True
        except Exception as e:
            log_exception(self.logger, "release_failed", e, id=phone_number_id)
            return False

    async def configure_phone_number(
        self,
        phone_number_id: str,
        connection_id: str | None = None,
        texml_application_id: str | None = None,
    ) -> bool:
        """Assign a phone number to a connection or TeXML application.

        The update-a-phone-number schema has no ``texml_application_id``; its only
        routing field is ``connection_id``, so a TeXML application id is sent
        there. That a TeXML application id is accepted as ``connection_id`` is
        NOT verified against the carrier (no doc or SDK says so either way).

        Returns:
            True only if Telnyx accepted the update. False on any failure, and
            without a request when neither id is given. Callers must not report
            success on False.
        """
        if connection_id and texml_application_id and connection_id != texml_application_id:
            raise ValueError("Pass connection_id or texml_application_id, not two different ids")
        target = connection_id or texml_application_id
        if not target:
            self.logger.error("configure_phone_number_without_target", id=phone_number_id)
            return False

        self.logger.info(
            "configuring_phone_number",
            id=phone_number_id,
            connection_id=connection_id,
            texml_application_id=texml_application_id,
        )

        try:
            client = await self._get_http_client()
            response = await client.patch(
                f"/phone_numbers/{phone_number_id}",
                json={"connection_id": target},
            )
            response.raise_for_status()
            return True
        except Exception as e:
            log_exception(self.logger, "configure_failed", e, id=phone_number_id)
            return False

    async def configure_phone_number_webhook(
        self,
        phone_number_id: str,
        voice_url: str,
        status_callback_url: str | None = None,
    ) -> bool:
        """Configure webhook URLs for a phone number via TeXML application.

        For Telnyx, we need to create/get a TeXML application with the webhook URL,
        then assign it to the phone number.

        Args:
            phone_number_id: Phone number ID
            voice_url: URL for incoming call webhooks
            status_callback_url: URL for status callbacks (optional)

        Returns:
            True if successful
        """
        self.logger.info(
            "configuring_phone_number_webhook",
            id=phone_number_id,
            voice_url=voice_url,
        )

        try:
            # Get or create TeXML application with our webhook URL
            texml_app_id = await self._get_or_create_texml_application(
                voice_url, status_callback_url
            )

            if not texml_app_id:
                self.logger.error("failed_to_get_texml_app")
                return False

            # Assign the TeXML application to the phone number
            return await self.configure_phone_number(
                phone_number_id=phone_number_id,
                texml_application_id=texml_app_id,
            )
        except Exception as e:
            log_exception(self.logger, "webhook_config_failed", e, id=phone_number_id)
            return False

    async def _get_or_create_texml_application(
        self,
        voice_url: str,
        status_callback_url: str | None = None,
    ) -> str | None:
        """Get or create a TeXML application with the specified webhook URL.

        Args:
            voice_url: URL for incoming call webhooks
            status_callback_url: URL for status callbacks (optional)

        Returns:
            TeXML application ID or None if failed
        """
        client = await self._get_http_client()
        app_name = TEXML_APP_NAME

        try:
            # List existing TeXML applications
            response = await client.get("/texml_applications")
            response.raise_for_status()
            data = response.json()

            # Look for existing app with our name
            for app in data.get("data", []):
                if app.get("friendly_name") == app_name:
                    app_id = app.get("id")
                    # Update the webhook URL in case it changed
                    update_payload: dict[str, str] = {
                        "friendly_name": app_name,
                        "voice_url": voice_url,
                    }
                    if status_callback_url:
                        update_payload["status_callback"] = status_callback_url

                    patched = await client.patch(
                        f"/texml_applications/{app_id}", json=update_payload
                    )
                    patched.raise_for_status()
                    self.logger.info("updated_texml_app", id=app_id)
                    return str(app_id)

            # Create new TeXML application
            create_payload: dict[str, str] = {
                "friendly_name": app_name,
                "voice_url": voice_url,
                "voice_method": "post",
            }
            if status_callback_url:
                create_payload["status_callback"] = status_callback_url
                create_payload["status_callback_method"] = "post"

            response = await client.post("/texml_applications", json=create_payload)
            response.raise_for_status()
            new_data = response.json()
            app_id = new_data.get("data", {}).get("id")
            self.logger.info("created_texml_app", id=app_id)
            return str(app_id) if app_id else None

        except Exception as e:
            log_exception(self.logger, "texml_app_error", e)
            return None

    def generate_answer_response(self, websocket_url: str, agent_id: str | None = None) -> str:  # noqa: ARG002
        """Generate TeXML response to answer a call and stream to WebSocket.

        Five attributes here are load-bearing and none of them are optional
        (attributes per https://developers.telnyx.com/docs/voice/programmable-voice/texml-verbs/stream):

        ``bidirectionalMode="rtp"``
            Telnyx defaults this to ``mp3``. On the default, audio the agent
            sends back is interpreted as an MP3 stream, and this bridge sends
            base64 G.711 µ-law — so the caller hears nothing while the logs show
            audio being written. Only ``rtp`` carries raw codec frames back.

        ``bidirectionalCodec="PCMU"``
            µ-law, matching the ``g711_ulaw`` format the realtime session is
            configured for in both directions. It is also Telnyx's default, but
            a default that silences a call if it ever moves is worth stating.

        ``bidirectionalSamplingRate="8000"``
            8 kHz, matching PCMU on the PSTN.

        ``codec="PCMU"``
            The inbound leg. Telnyx defaults it to ``default``, the call's own
            codec, which can be PCMA or G722 if negotiated. The bridge decodes
            inbound audio as G.711 µ-law, so the document asks for PCMU. That is
            all this code guarantees: it states the request. It does not check
            the codec Telnyx delivers (the bridge reads none from the start
            frame), and that Telnyx honours it on every call has not been
            exercised against the carrier.

        ``enableReconnect="false"``
            Telnyx defaults this to true and, after a disconnect, reconnects to
            the same URL, query string included. The stream token in that URL is
            single-use, so the reconnect is refused and the call is left
            half-dead. Turning it off ends the stream cleanly instead.

        ``<Hangup/>`` closes the leg the moment the stream ends. Telnyx documents
        ``<Connect>`` as running the *next* instruction once the connected service
        stops, so anything between Connect and Hangup is time the caller spends
        listening to silence after the conversation is over. An earlier version of
        this carried a ``<Pause length="40"/>`` there, copied from a reference
        implementation as a guard against Connect returning early; it guards
        nothing Connect does not already guarantee, and it ended every call with
        forty seconds of dead air.

        Args:
            websocket_url: WebSocket URL for media streaming
            agent_id: Optional agent ID for context

        Returns:
            TeXML response string
        """
        # Build TeXML with proper XML escaping for & in URLs
        escaped_ws_url = websocket_url.replace("&", "&amp;")

        texml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Connect>
        <Stream url="{escaped_ws_url}" codec="PCMU" enableReconnect="false" bidirectionalMode="rtp" bidirectionalCodec="PCMU" bidirectionalSamplingRate="8000" />
    </Connect>
    <Hangup/>
</Response>"""

        return texml

    def generate_gather_response(
        self,
        message: str,
        action_url: str,
        num_digits: int = 1,
        timeout: int = 5,
    ) -> str:
        """Generate TeXML response to gather DTMF input.

        Args:
            message: Message to speak before gathering
            action_url: URL to send gathered digits to
            num_digits: Number of digits to gather
            timeout: Timeout in seconds

        Returns:
            TeXML response string
        """
        escaped_action_url = action_url.replace("&", "&amp;")

        texml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Gather numDigits="{num_digits}" action="{escaped_action_url}" method="POST" timeout="{timeout}">
        <Say>{message}</Say>
    </Gather>
</Response>"""

        return texml

    async def close(self) -> None:
        """Close the HTTP client."""
        if self._http_client:
            await self._http_client.aclose()
            self._http_client = None
