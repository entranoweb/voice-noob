"""The few Twilio REST calls and checks the phone leg needs, over plain httpx.

No Twilio package is imported: creating a call, ending it, listing its
recordings and checking a request signature are four small things, and keeping
them here keeps the caller's dependencies to two.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import hashlib
import hmac
import logging
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from xml.sax.saxutils import quoteattr

import httpx

from synthiq_caller.backoff import RetryPolicy, Sleep, retryable_status, send_with_backoff

logger = logging.getLogger(__name__)

API_BASE = "https://api.twilio.com"
STATUS_EVENTS = ("initiated", "ringing", "answered", "completed")
ENDED_STATUSES = frozenset({"completed", "busy", "failed", "no-answer", "canceled"})


# A call in any of these states is live (Calls resource, ``Status``).
LIVE_STATUSES = frozenset({"queued", "ringing", "in-progress"})
# An unconfirmed create is looked for by From, To and live status, with no time filter: any
# live call from our From to our To is ours (the line guard allows one).
MAX_LOOKUP_PAGES = 5


class MissingCredentials(RuntimeError):
    pass


class ProviderRefused(RuntimeError):
    """A provider's API answered 4xx or 5xx: the request was not carried out."""

    def __init__(self, provider: str, status_code: int, detail: str = "") -> None:
        suffix = f" {detail}" if detail else ""
        super().__init__(f"{provider} refused the request: {status_code}{suffix}")
        self.provider = provider
        self.status_code = status_code


class CallCreateUncertain(RuntimeError):
    """The create request may have reached Twilio and made a call; it was not sent again.

    ``line_clear`` is True only when every live call found for this From and To was hung up
    and the carrier confirmed it. Otherwise the line must be treated as possibly live.
    """

    def __init__(self, message: str, *, line_clear: bool = False) -> None:
        super().__init__(message)
        self.line_clear = line_clear


def _could_not_have_been_sent(error: httpx.TransportError) -> bool:
    """A connection that never opened: nothing reached Twilio, so a create may be retried."""
    return isinstance(error, httpx.ConnectError | httpx.ConnectTimeout)


@dataclass(frozen=True)
class Credentials:
    account_sid: str
    # Signs Twilio's requests to us, and authenticates ours unless an API key is given.
    auth_token: str
    api_key_sid: str = ""
    api_key_secret: str = ""

    @staticmethod
    def from_env(env: Mapping[str, str]) -> Credentials:
        sid = env.get("TWILIO_ACCOUNT_SID", "").strip()
        token = env.get("TWILIO_AUTH_TOKEN", "").strip()
        key_sid = env.get("TWILIO_API_KEY_SID", "").strip()
        key_secret = env.get("TWILIO_API_KEY_SECRET", "").strip()
        missing = [
            name
            for name, value in (("TWILIO_ACCOUNT_SID", sid), ("TWILIO_AUTH_TOKEN", token))
            if not value
        ]
        if bool(key_sid) != bool(key_secret):
            missing.append("TWILIO_API_KEY_SID and TWILIO_API_KEY_SECRET (set both or neither)")
        if missing:
            raise MissingCredentials(
                "cannot place a call: missing " + ", ".join(missing) + " in the environment"
            )
        return Credentials(sid, token, key_sid, key_secret)

    def basic_auth(self) -> tuple[str, str]:
        if self.api_key_sid:
            return self.api_key_sid, self.api_key_secret
        return self.account_sid, self.auth_token


def stream_twiml(stream_url: str, parameters: Mapping[str, str] | None = None) -> str:
    """TwiML that connects the call to a bidirectional media stream and nothing else.

    Twilio drops any query string from a stream URL, so values travel as
    ``<Parameter>`` elements and arrive in the stream's ``start`` message.
    """
    inner = "".join(
        f"<Parameter name={quoteattr(name)} value={quoteattr(value)}/>"
        for name, value in (parameters or {}).items()
    )
    stream = f"<Stream url={quoteattr(stream_url)}>{inner}</Stream>"
    return f"<Response><Connect>{stream}</Connect></Response>"


def expected_signature(auth_token: str, url: str, params: Mapping[str, str] | None = None) -> str:
    """The ``X-Twilio-Signature`` Twilio would send for this request.

    HMAC-SHA1 over the full URL exactly as Twilio requested it (query string
    included), followed, for a form POST, by each parameter name and value in
    name order; base64 of the digest. For a GET there are no body parameters.
    """
    data = url + "".join(f"{name}{value}" for name, value in sorted((params or {}).items()))
    digest = hmac.new(auth_token.encode(), data.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def valid_signature(
    auth_token: str, url: str, signature: str, params: Mapping[str, str] | None = None
) -> bool:
    if not auth_token or not signature:
        return False
    return hmac.compare_digest(expected_signature(auth_token, url, params), signature)


class CallControl(Protocol):
    """What the phone leg needs from a carrier's control API."""

    async def create_call(
        self,
        *,
        to: str,
        from_: str,
        twiml: str,
        status_callback: str,
        record: bool,
        timeout_s: int,
        time_limit_s: int,
    ) -> str:
        """Place the call and return the carrier's call id."""
        ...

    async def end_call(self, call_sid: str) -> None: ...


class TwilioRest:
    def __init__(
        self,
        credentials: Credentials,
        *,
        client: httpx.AsyncClient | None = None,
        base_url: str = API_BASE,
        policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen
        sleep: Sleep = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        jitter: Callable[[], float] = random.random,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._now = now
        self._host = base_url
        self._credentials = credentials
        self._client = client or httpx.AsyncClient(timeout=30)
        self._policy = policy
        self._sleep = sleep
        self._clock = clock
        self._jitter = jitter
        self._root = f"{base_url}/2010-04-01/Accounts/{credentials.account_sid}"

    async def _send(
        self,
        send: Callable[[], Awaitable[httpx.Response]],
        *,
        retry_transport: Callable[[httpx.TransportError], bool] = lambda _: True,
        retry_status: Callable[[int], bool] = retryable_status,
    ) -> httpx.Response:
        return await send_with_backoff(
            send,
            policy=self._policy,
            sleep=self._sleep,
            clock=self._clock,
            jitter=self._jitter,
            retry_transport=retry_transport,
            retry_status=retry_status,
            now=self._now,
        )

    async def _post(
        self,
        path: str,
        data: list[tuple[str, str]],
        *,
        retry_transport: Callable[[httpx.TransportError], bool] = lambda _: True,
        retry_status: Callable[[int], bool] = retryable_status,
        on_refused: Callable[[ProviderRefused], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        response = await self._send(
            lambda: self._client.post(
                f"{self._root}{path}",
                data=dict_of_lists(data),
                auth=self._credentials.basic_auth(),
            ),
            retry_transport=retry_transport,
            retry_status=retry_status,
        )
        if response.status_code >= 400:
            # The body names the cause (unverified number, geo permission, bad TwiML).
            refused = ProviderRefused("Twilio", response.status_code, response.text)
            if on_refused is not None:
                await on_refused(refused)
            raise refused
        payload: dict[str, Any] = response.json()
        return payload

    async def create_call(
        self,
        *,
        to: str,
        from_: str,
        twiml: str,
        status_callback: str,
        record: bool,
        timeout_s: int,
        time_limit_s: int,
    ) -> str:
        data: list[tuple[str, str]] = [
            ("To", to),
            ("From", from_),
            ("Twiml", twiml),
            ("Timeout", str(timeout_s)),
            # Twilio ends the call itself after this many seconds (Calls create, TimeLimit:
            # 1 to 14400, default 14400): a dead caller cannot leave a line live for hours.
            ("TimeLimit", str(time_limit_s)),
            ("StatusCallback", status_callback),
            # GET, so the same small server that takes the media stream can answer it.
            ("StatusCallbackMethod", "GET"),
        ]
        data.extend(("StatusCallbackEvent", event) for event in STATUS_EVENTS)
        if record:
            data.extend([("Record", "true"), ("RecordingChannels", "dual")])
        try:
            # Only 429 (Twilio did not create the call) waits and retries. A 4xx refusal does
            # not, and a 5xx or a transport failure after the request may have gone out is
            # never retried: the call may exist already (never two calls to one line).
            payload = await self._post(
                "/Calls.json",
                data,
                retry_transport=_could_not_have_been_sent,
                retry_status=lambda status: status == 429,
                on_refused=lambda refused: self._after_server_error(to, from_, refused),
            )
        except httpx.TransportError as error:
            raise await self._after_unconfirmed_create(to, from_, error) from error
        return str(payload["sid"])

    async def _after_server_error(self, to: str, from_: str, refused: ProviderRefused) -> None:
        """A 5xx on create may follow a created call: hang up any live one, then fail.

        The line stays unsafe whatever is found (the caller sees no call id), and the error
        raised is still the 5xx refusal.
        """
        if refused.status_code < 500:
            return
        try:
            for sid in await self._live_calls(to, from_):
                await self.end_call(sid)
        except Exception as error:  # noqa: BLE001 - the refusal is what is raised
            logger.warning(
                "after a %s on create: %s: %s", refused.status_code, type(error).__name__, error
            )

    async def _after_unconfirmed_create(
        self, to: str, from_: str, error: httpx.TransportError
    ) -> CallCreateUncertain:
        """Hang up whatever the lost create made, so no orphan call stays live."""
        what = f"{type(error).__name__}: {error}"
        try:
            live = await self._live_calls(to, from_)
        except Exception as lookup_error:  # noqa: BLE001 - any failure leaves the line unsafe
            return CallCreateUncertain(
                f"the create call was lost ({what}) and the lookup for a live call from "
                f"{from_} to {to} failed ({type(lookup_error).__name__}: {lookup_error}); "
                "the line may be live and the create was not repeated"
            )
        try:
            for sid in live:
                await self.end_call(sid)
        except Exception as end_error:  # noqa: BLE001
            return CallCreateUncertain(
                f"the create call was lost ({what}); hanging up a call it made failed "
                f"({type(end_error).__name__}: {end_error}); the line may be live"
            )
        if live:
            logger.warning("hung up %d call(s) left by a lost create (%s)", len(live), what)
            return CallCreateUncertain(
                f"the create call was lost ({what}); {len(live)} live call(s) it made were "
                "hung up and the create was not repeated",
                line_clear=True,
            )
        return CallCreateUncertain(
            f"the create call was lost ({what}) and no live call was found; "
            "the create was not repeated"
        )

    async def _get_page(self, url: str, params: dict[str, str] | None) -> httpx.Response:
        return await self._client.get(url, params=params, auth=self._credentials.basic_auth())

    async def _live_calls(self, to: str, from_: str) -> list[str]:
        """Sids of every live call from ``from_`` to ``to`` (a read).

        One request per live status, filtered server side by Status, From and To, and no
        StartTime filter (a call still queued has no start time yet). Pages are followed up
        to ``MAX_LOOKUP_PAGES``; more than that is a failed lookup, never a partial answer.
        """
        found: dict[str, None] = {}
        for status in sorted(LIVE_STATUSES):
            url: str = f"{self._root}/Calls.json"
            params: dict[str, str] | None = {
                "From": from_,
                "To": to,
                "Status": status,
                "PageSize": "50",
            }
            for _ in range(MAX_LOOKUP_PAGES):
                response = await self._send(functools.partial(self._get_page, url, params))
                if response.status_code >= 400:
                    raise ProviderRefused("Twilio", response.status_code, "(live-call lookup)")
                body = response.json()
                for call in body.get("calls", []):
                    if call.get("status") in LIVE_STATUSES and call.get("sid"):
                        found[str(call["sid"])] = None
                following = body.get("next_page_uri")
                if not following:
                    break
                url, params = f"{self._host}{following}", None
            else:
                raise RuntimeError(
                    f"more than {MAX_LOOKUP_PAGES} pages of {status} calls from {from_} to {to}"
                )
        return list(found)

    async def end_call(self, call_sid: str) -> None:
        await self._post(f"/Calls/{call_sid}.json", [("Status", "completed")])

    async def list_recordings(self, call_sid: str) -> list[dict[str, Any]]:
        response = await self._client.get(
            f"{self._root}/Calls/{call_sid}/Recordings.json", auth=self._credentials.basic_auth()
        )
        response.raise_for_status()
        recordings: list[dict[str, Any]] = response.json().get("recordings", [])
        return recordings

    async def find_number(self, number: str) -> dict[str, Any] | None:
        """One of the account's own numbers, or None when it does not hold it.

        A read only: nothing is dialled and nothing is changed. A caller ID that
        was verified rather than bought is not one of the account's numbers and
        is not found here.
        """
        response = await self._client.get(
            f"{self._root}/IncomingPhoneNumbers.json",
            params={"PhoneNumber": number},
            auth=self._credentials.basic_auth(),
        )
        if response.status_code >= 400:
            raise ProviderRefused("Twilio", response.status_code)
        held: list[dict[str, Any]] = response.json().get("incoming_phone_numbers", [])
        return held[0] if held else None

    async def aclose(self) -> None:
        await self._client.aclose()


def dict_of_lists(pairs: list[tuple[str, str]]) -> dict[str, list[str]]:
    """Form data that keeps repeated names (``StatusCallbackEvent`` is sent four times)."""
    grouped: dict[str, list[str]] = {}
    for name, value in pairs:
        grouped.setdefault(name, []).append(value)
    return grouped
