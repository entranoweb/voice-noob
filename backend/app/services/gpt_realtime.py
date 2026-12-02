"""GPT Realtime API service for Premium tier voice agents."""

import asyncio
import contextlib
import json
import random
import re
import time
import types
import uuid
from collections import defaultdict
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Self

import structlog
from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types.realtime.realtime_session_create_request import (
    RealtimeSessionCreateRequest,
)
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.api.integrations import get_workspace_integrations
from app.api.settings import get_user_api_keys
from app.core.auth import user_id_to_uuid
from app.core.config import settings
from app.core.limits import MARKER_RESERVE, TRANSCRIPT_MAX_CHARS, truncation_marker
from app.core.log_redaction import describe_value, log_exception, redact_arguments, scrub_text
from app.core.safe_http import assert_public_url
from app.db.session import DbScope
from app.monitoring.metrics import record_fatal_provider_error, record_realtime_connect
from app.services.call_context import CallContext
from app.services.realtime_models import input_transcription, realtime_model_for_tier
from app.services.tool_answers import ToolAnswers
from app.services.tool_events import record_tool_event
from app.services.tools.registry import ToolRegistry

logger = structlog.get_logger()

# First backoff between handshake attempts; doubles each time, jittered.
_CONNECT_BACKOFF_BASE_S = 0.25
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR = 500
# Least time an attempt is given even when the budget is nearly spent.
_MIN_ATTEMPT_S = 0.5
# A 429 carrying one of these is the account, not a burst: retrying cannot help.
_NON_RETRYABLE_RATE_LIMIT_CODES = frozenset(
    {"insufficient_quota", "billing_hard_limit_reached", "billing_not_active", "access_terminated"}
)


class RealtimeConnectError(Exception):
    """The Realtime websocket handshake failed for good.

    ``code`` is what to count and log it under: the provider's error code from
    the rejection body when there is one, else ``handshake_http_<status>`` or
    the exception type for a connect error.
    """

    def __init__(self, code: str, status: int | None = None) -> None:
        super().__init__(f"realtime handshake failed: {code}")
        self.code = code
        self.status = status

    @property
    def key_refused(self) -> bool:
        """The provider refused the workspace's credentials (401 or 403)."""
        return self.status in (401, 403)

    @property
    def account_error(self) -> bool:
        """The account, not the key or the moment: quota, billing, termination."""
        return self.code in _NON_RETRYABLE_RATE_LIMIT_CODES


def _handshake_status(exc: BaseException) -> int | None:
    """HTTP status of a rejected handshake, or None for any other error.

    ``client.realtime.connect(...)`` does not go through the SDK's HTTP client:
    ``AsyncRealtimeConnectionManager._connect_ws`` (openai/resources/realtime/
    realtime.py) awaits ``websockets.asyncio.client.connect`` (via
    openai/lib/_websocket.py), and a rejected upgrade surfaces as
    ``websockets.exceptions.InvalidStatus`` carrying the response, not as an
    ``openai.RateLimitError``.
    """
    if isinstance(exc, InvalidStatus):
        return int(exc.response.status_code)
    return None


def _handshake_error_code(exc: InvalidStatus) -> str:
    """The provider's error code from a rejection body, else the HTTP status."""
    with contextlib.suppress(ValueError, AttributeError, TypeError):
        body = json.loads(exc.response.body or b"")
        code = body["error"]["code"]
        if isinstance(code, str) and code:
            return code[:64]
    return f"handshake_http_{exc.response.status_code}"


# Close reasons that are the provider being busy or down, not the account.
_TRANSIENT_CLOSE_CODES = frozenset(
    {"overloaded", "server_error", "rate_limit_exceeded", "service_unavailable"}
)


def _close_code(exc: ConnectionClosed) -> str | None:
    """The provider's short word from a close reason, or None if there is none.

    OpenAI closes with ``invalid_request_error.invalid_api_key``: only the last
    dotted part, restricted to word characters, is kept, so nothing else the
    provider put in the reason can reach a log, a row or a browser.
    """
    reason = exc.rcvd.reason if exc.rcvd is not None else ""
    word = reason.rsplit(".", 1)[-1]
    return word[:64] if re.fullmatch(r"\w+", word) else None


def provider_close_error(exc: ConnectionClosed) -> RealtimeConnectError | None:
    """The connect error a provider's close stands for, if it names one.

    A refused key is a 401; an account-level code (quota, billing) is a 429 that
    ``account_error`` recognises; a busy or failing provider has no status.
    A close that names none of these is not ours to classify: None.
    """
    code = _close_code(exc)
    if code == "invalid_api_key":
        return RealtimeConnectError(code, 401)
    if code in _NON_RETRYABLE_RATE_LIMIT_CODES:
        return RealtimeConnectError(code, 429)
    if code in _TRANSIENT_CLOSE_CODES:
        return RealtimeConnectError(code, None)
    return None


def _closed_during_setup(exc: ConnectionClosed) -> RealtimeConnectError:
    """A socket the provider closed while the session was being configured.

    Any close here is a connection that did not hold, so an unrecognised one is
    still an error of ours to report, under the provider's word if it sent one.
    """
    return provider_close_error(exc) or RealtimeConnectError(
        _close_code(exc) or "ws_closed_during_setup"
    )


def _is_retryable_handshake_error(exc: BaseException) -> bool:
    """429, 5xx and connect-level failures are worth another try; other 4xx are not."""
    status = _handshake_status(exc)
    if status is not None:
        if isinstance(exc, InvalidStatus) and _handshake_error_code(exc) in (
            _NON_RETRYABLE_RATE_LIMIT_CODES
        ):
            return False
        return status == _HTTP_TOO_MANY_REQUESTS or status >= _HTTP_SERVER_ERROR
    return isinstance(exc, OSError | TimeoutError)


# Longest provider error message that is logged. The message is scrubbed first.
_PROVIDER_ERROR_MESSAGE_MAX_CHARS = 300
_PROVIDER_ERROR_FIELD_MAX_CHARS = 100


def _bounded(value: object, limit: int) -> str | None:
    """``value`` scrubbed (phones, emails, URL query secrets) and cut to ``limit``."""
    if value is None:
        return None
    text = scrub_text(value)
    return text if len(text) <= limit else text[:limit] + "..."


def provider_error_fields(event: Any, openai_session_id: str | None = None) -> dict[str, Any]:
    """The fields every log line about an OpenAI ``error`` event carries.

    ``error_event_id`` is the id of the *client* event that caused the error
    (the one this process sent), ``error_param`` the field it objected to.
    The message can echo what was sent, so it is scrubbed and bounded; the
    other strings are provider-controlled and are bounded too.
    """
    error = getattr(event, "error", None)
    return {
        "openai_session_id": openai_session_id,
        "error_type": _bounded(getattr(error, "type", None), _PROVIDER_ERROR_FIELD_MAX_CHARS),
        "error_code": _bounded(getattr(error, "code", None), _PROVIDER_ERROR_FIELD_MAX_CHARS),
        "error_event_id": _bounded(
            getattr(error, "event_id", None), _PROVIDER_ERROR_FIELD_MAX_CHARS
        ),
        "error_param": _bounded(getattr(error, "param", None), _PROVIDER_ERROR_FIELD_MAX_CHARS),
        "error_message": _bounded(
            getattr(error, "message", None), _PROVIDER_ERROR_MESSAGE_MAX_CHARS
        ),
    }


def _handshake_request_id(headers: Any) -> str | None:
    """OpenAI's ``x-request-id`` from handshake response headers, if present."""
    with contextlib.suppress(Exception):  # diagnostics only
        value = headers.get("x-request-id")
        if value:
            return str(value)[:100]
    return None


def _connection_request_id(connection: Any) -> str | None:
    """``x-request-id`` of the handshake that opened ``connection``, if OpenAI sent one.

    ``AsyncRealtimeConnection._connection`` is the websockets connection and its
    ``response`` the handshake response (a private SDK attribute, so every step
    tolerates its absence).
    """
    try:
        response = getattr(getattr(connection, "_connection", None), "response", None)
        return _handshake_request_id(getattr(response, "headers", None))
    except Exception:  # diagnostics only: a private attribute must never break a connect
        return None


def _failed_handshake_request_id(exc: BaseException) -> str | None:
    if isinstance(exc, InvalidStatus):
        return _handshake_request_id(exc.response.headers)
    return None


# Language code to human-readable name mapping
LANGUAGE_NAMES: dict[str, str] = {
    "en-US": "English",
    "en-GB": "English (British)",
    "es-ES": "Spanish",
    "es-MX": "Spanish (Mexican)",
    "fr-FR": "French",
    "de-DE": "German",
    "it-IT": "Italian",
    "pt-BR": "Portuguese (Brazilian)",
    "pt-PT": "Portuguese",
    "nl-NL": "Dutch",
    "ja-JP": "Japanese",
    "ko-KR": "Korean",
    "zh-CN": "Chinese (Mandarin)",
    "zh-TW": "Chinese (Traditional)",
    "ru-RU": "Russian",
    "ar-SA": "Arabic",
    "hi-IN": "Hindi",
    "pl-PL": "Polish",
    "tr-TR": "Turkish",
    "vi-VN": "Vietnamese",
    "th-TH": "Thai",
    "id-ID": "Indonesian",
    "ms-MY": "Malay",
    "fil-PH": "Filipino",
}


def _assert_ga_session(config: dict[str, Any]) -> None:
    """Fail here rather than silently on the server.

    Neither `session.update` nor `send` validates: the first casts, the second
    transforms. A malformed session therefore reaches OpenAI intact and comes
    back as an asynchronous `error` event that nothing on this path is waiting
    for, leaving the session on its defaults for the rest of the call. Checking
    the payload against the SDK's own GA model turns that into an exception at
    the point the mistake was made.

    The model allows extra keys, so a leftover beta field would pass validation;
    the keys are checked against the model's fields for that reason. This is the
    check that would have caught `modalities` and `input_audio_format` outliving
    the move to the GA namespace.
    """
    unknown = set(config) - set(RealtimeSessionCreateRequest.model_fields)
    if unknown:
        raise ValueError(f"not fields of a GA realtime session: {sorted(unknown)}")
    RealtimeSessionCreateRequest.model_validate(config)


def build_instructions_with_language(
    system_prompt: str,
    language: str,
    enabled_tools: list[str] | None = None,
    timezone: str | None = None,
) -> str:
    """Build comprehensive voice agent instructions.

    Wraps the user's custom system prompt with voice-specific configuration
    including language requirements, conversation guidelines, and tool context.

    Args:
        system_prompt: The agent's custom system prompt (from frontend UI)
        language: Language code (e.g., "en-US", "es-ES")
        enabled_tools: List of enabled tool IDs (optional, for context)
        timezone: Workspace timezone (e.g., "America/New_York", "UTC")

    Returns:
        Complete instructions string optimized for voice conversations
    """
    language_name = LANGUAGE_NAMES.get(language, language)
    tz_name = timezone or "UTC"

    # Get current date/time in the workspace timezone for context
    from datetime import datetime

    try:
        from zoneinfo import ZoneInfo

        tz = ZoneInfo(tz_name)
        now = datetime.now(tz)
        current_datetime = now.strftime("%A, %B %d, %Y at %I:%M %p")
    except Exception:
        # Fallback if timezone is invalid
        current_datetime = datetime.now().strftime("%A, %B %d, %Y at %I:%M %p")

    # Build the complete voice agent instructions
    instructions = f"""[CONTEXT]
Language: {language_name}
Timezone: {tz_name}
Current: {current_datetime}

[RULES]
- Speak ONLY in {language_name}
- All times are in {tz_name} timezone
- For booking tools, use ISO format with timezone offset (e.g., 2024-12-01T14:00:00-05:00)
- Keep responses concise - this is voice, not text
- Summarize tool results naturally

[YOUR ROLE]
{system_prompt}"""

    return instructions


# How a transcript line starts, by role. Any role but the caller's reads as the agent.
_ROLE_LABELS: defaultdict[str, str] = defaultdict(
    lambda: "[Assistant]: ", {"user": "[User]: ", "assistant": "[Assistant]: "}
)


class TranscriptEntry:
    """Single transcript entry representing one turn in the conversation."""

    def __init__(self, role: str, content: str, timestamp: str | None = None) -> None:
        from datetime import UTC, datetime

        self.role = role  # "user" or "assistant"
        self.content = content
        self.timestamp = timestamp or datetime.now(UTC).isoformat()

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content, "timestamp": self.timestamp}


class GPTRealtimeSession:
    """Manages a GPT Realtime API session for a voice call.

    Handles:
    - WebSocket connection to OpenAI Realtime API
    - Internal tool integration
    - Audio streaming
    - Tool call routing to internal tool handlers
    - Transcript accumulation
    """

    def __init__(
        self,
        db: AsyncSession | None,
        user_id: int,
        agent_config: dict[str, Any],
        session_id: str | None = None,
        workspace_id: uuid.UUID | None = None,
        *,
        db_scope: DbScope | None = None,
        call_id: str | None = None,
    ) -> None:
        """Initialize GPT Realtime session.

        Args:
            db: A database session shared by everything this session does, for
                callers whose own session is short (the embed widget). A phone
                call or a browser call passes ``db_scope`` instead and ``None``
                here: the session lasts minutes, and a session held that long
                keeps a pooled connection for all of them.
            db_scope: Opens a short-lived session for each read or tool call, so
                no connection is held while the model or the carrier is awaited.
            user_id: User ID (int, from users.id)
            agent_config: Agent configuration (system prompt, enabled integrations, etc.)
            session_id: Optional session ID
            workspace_id: Workspace UUID (required for API key isolation)
            call_id: The id the call is known by outside this process: the
                carrier's call id for a phone call, the conversation id for a
                browser or embed socket. Bound into every log line.
        """
        if db_scope is None:
            shared = db

            @contextlib.asynccontextmanager
            async def _borrowed() -> AsyncIterator[AsyncSession]:
                yield shared  # type: ignore[misc]

            self._db_scope: Any = _borrowed
            # A borrowed session is the caller's own: recording must never commit it.
            self._recording_scope: DbScope | None = None
        else:
            self._db_scope = db_scope
            self._recording_scope = db_scope
        self.user_id = user_id  # int for ToolRegistry (Contact queries)
        self.user_id_uuid = user_id_to_uuid(user_id)  # UUID for UserSettings queries
        self.workspace_id = workspace_id  # For workspace-isolated API key lookup
        self.agent_config = agent_config
        # Chosen by the agent's pricing tier, as on the browser and embed paths.
        # A config without a tier gets the premium model, as before.
        self._realtime_model = realtime_model_for_tier(
            str(agent_config.get("pricing_tier") or "premium")
        )
        self.session_id = session_id or str(uuid.uuid4())
        self.connection: Any = None
        self.tool_registry: ToolRegistry | None = None
        # The verified caller, known only once the carrier's stream announces
        # the call, which is after ``initialize``; applied to the registry then.
        self.call_context: CallContext | None = None
        self.client: AsyncOpenAI | None = None
        # Transcript accumulation
        self._transcript_entries: list[TranscriptEntry] = []
        self._current_assistant_text: str = ""
        # Length of the transcript as ``get_transcript`` renders it (labels and
        # blank lines included) so far, and the content characters dropped once
        # it reached its budget. The budget is TRANSCRIPT_MAX_CHARS less the room
        # for the marker, so the rendered text with its marker is within the cap.
        # A long call is cut, never failed.
        self._transcript_chars: int = 0
        self._transcript_omitted: int = 0
        self._transcript_cap_logged = False
        # Initial greeting (triggered after event loop starts to avoid race condition)
        self._pending_initial_greeting: str | None = None
        self._greeting_triggered: bool = False
        # Tool names offered to the model for this call. None until the session
        # is configured; a call for any other name is refused, not executed.
        self._allowed_tool_names: set[str] | None = None
        self.logger = logger.bind(
            component="gpt_realtime",
            session_id=self.session_id,
            call_id=call_id,
            user_id=str(user_id),
            workspace_id=str(workspace_id) if workspace_id else None,
        )
        # OpenAI's own ids for this session, learned from ``session.created``
        # and the handshake response.
        self.openai_session_id: str | None = None
        self.openai_request_id: str | None = None

    async def initialize(self) -> None:
        """Initialize the Realtime session with internal tools."""
        self.logger.info("gpt_realtime_session_initializing")

        # Get user's API keys from settings (uses UUID)
        # Workspace isolation: only use workspace-specific API keys, no fallback
        # One short session for everything read here, released before the
        # key checks (which may resolve a hostname) and before the model is
        # connected to.
        async with self._db_scope() as db:
            user_settings = await get_user_api_keys(
                self.user_id_uuid, db, workspace_id=self.workspace_id
            )
            integrations: dict[str, Any] = {}
            if user_settings and self.workspace_id:
                integrations = await get_workspace_integrations(
                    self.user_id_uuid, self.workspace_id, db
                )
            # The registry is only asked for tool definitions; every tool call
            # runs on a registry bound to its own session (``handle_tool_call``).
            self.tool_registry = ToolRegistry(
                db, self.user_id, integrations=integrations, workspace_id=self.workspace_id
            )

        if not user_settings:
            self.logger.warning("workspace_missing_settings", workspace_id=str(self.workspace_id))
            raise ValueError(
                "API keys not configured for this workspace. Please add them in Settings > Workspace API Keys."
            )

        # Check which provider to use (Azure or OpenAI)
        provider = getattr(user_settings, "openai_provider", "openai") or "openai"
        self._openai_provider = provider

        if provider == "azure":
            # Use Azure OpenAI
            if not user_settings.azure_openai_endpoint or not user_settings.azure_openai_api_key:
                self.logger.warning(
                    "workspace_missing_azure_openai_key", workspace_id=str(self.workspace_id)
                )
                raise ValueError(
                    "Azure OpenAI credentials not configured for this workspace. Please add them in Settings > Workspace API Keys."
                )
            # The endpoint is whatever the workspace saved. Refuse one that
            # leads into a private network before any audio or key is sent.
            await assert_public_url(user_settings.azure_openai_endpoint)
            self.client = AsyncAzureOpenAI(
                azure_endpoint=user_settings.azure_openai_endpoint,
                api_key=user_settings.azure_openai_api_key,
                api_version="2024-10-01-preview",
            )
            self._azure_deployment_name: str | None = (
                user_settings.azure_openai_deployment_name or self._realtime_model
            )
            self.logger.info("using_azure_openai", deployment=self._azure_deployment_name)
        else:
            # Use direct OpenAI
            if not user_settings.openai_api_key:
                self.logger.warning(
                    "workspace_missing_openai_key", workspace_id=str(self.workspace_id)
                )
                raise ValueError(
                    "OpenAI API key not configured for this workspace. Please add it in Settings > Workspace API Keys."
                )
            self.client = AsyncOpenAI(api_key=user_settings.openai_api_key)
            self._azure_deployment_name = None
            self.logger.info("using_openai_direct")

        self.tool_registry.set_call_context(self.call_context)

        # Connect to OpenAI Realtime API
        await self._connect_realtime_api()

        self.logger.info("gpt_realtime_session_initialized")

    def set_call_context(self, call_context: CallContext | None) -> None:
        """Tell the tools who is on the line (server-side, never from the model)."""
        self.call_context = call_context
        if self.tool_registry:
            self.tool_registry.set_call_context(call_context)

    async def _connect_realtime_api(self) -> None:
        """Establish connection to OpenAI Realtime API using official SDK."""
        if not self.client:
            raise ValueError("OpenAI client not initialized")

        # Use Azure deployment name if Azure, otherwise use OpenAI model
        if self._openai_provider == "azure" and self._azure_deployment_name:
            model = self._azure_deployment_name
            self.logger.info("connecting_to_azure_openai_realtime", deployment=model)
        else:
            # The model the agent's pricing tier names; see app.services.realtime_models.
            model = self._realtime_model
            self.logger.info("connecting_to_openai_realtime", model=model)

        connect_started = time.monotonic()
        try:
            try:
                self.connection = await self._open_connection_with_retry(model)
            except BaseException:
                self._observe_connect(connect_started, ok=False)
                raise
            self._observe_connect(connect_started, ok=True)
            self.openai_request_id = _connection_request_id(self.connection)
            if self.openai_request_id:
                self.logger = self.logger.bind(openai_request_id=self.openai_request_id)

            self.logger.info("realtime_connection_established")

            # Configure session with internal tools. A provider that refuses the
            # key does so here, after the upgrade: it closes the socket (3000,
            # "invalid_request_error.invalid_api_key") rather than failing it.
            try:
                await self._configure_session()
            except ConnectionClosed as exc:
                error = _closed_during_setup(exc)
                record_fatal_provider_error(error.code)
                raise error from exc

            self.logger.info("connected_to_openai_realtime")

        except Exception as e:
            log_exception(self.logger, "realtime_connection_failed", e)
            # ``initialize`` failing means ``cleanup`` never runs: a socket that
            # opened but could not be configured would otherwise leak.
            if self.connection is not None:
                connection, self.connection = self.connection, None
                with contextlib.suppress(Exception):
                    await connection.close()
            raise

    def _observe_connect(self, started: float, *, ok: bool) -> None:
        """Total connect time, retries and backoff included, by outcome."""
        record_realtime_connect(
            provider=self._openai_provider,
            tier=self.agent_config.get("pricing_tier"),
            seconds=time.monotonic() - started,
            ok=ok,
        )

    async def _open_connection_with_retry(self, model: str) -> Any:
        """Open the Realtime websocket, retrying a refused handshake briefly.

        A 429, a 5xx or a connect error is retried with jittered exponential
        backoff until ``REALTIME_CONNECT_RETRY_BUDGET_S`` is spent; any other
        failure stops at once. Each attempt is bounded by the remaining budget,
        with a floor of ``_MIN_ATTEMPT_S`` (0.5 s), so a hung connect cannot
        outlast it. Every failure ends as :class:`RealtimeConnectError`,
        counted by code.
        """
        assert self.client is not None
        budget = settings.REALTIME_CONNECT_RETRY_BUDGET_S
        started = time.monotonic()
        attempt = 0
        while True:
            attempt += 1
            try:
                # GA realtime namespace (client.realtime), not client.beta.realtime.
                # The two namespaces emit different event names for the same events:
                # beta sends response.audio.delta, GA sends response.output_audio.delta.
                # Event handlers across gpt_realtime/telephony_ws/embed are on the GA
                # names, so this must stay on the GA namespace or nothing will match.
                # Each attempt is bounded by what is left of the budget (websockets'
                # own open timeout is 10 s), so a hung connect cannot outlast it.
                left = budget - (time.monotonic() - started)
                async with asyncio.timeout(max(left, _MIN_ATTEMPT_S)):
                    return await self.client.realtime.connect(model=model).__aenter__()
            except Exception as exc:
                if isinstance(exc, InvalidStatus):
                    code = _handshake_error_code(exc)
                elif isinstance(exc, TimeoutError):
                    code = "handshake_timeout"
                else:
                    code = "connect_error"
                retryable = _is_retryable_handshake_error(exc)
                delay = _CONNECT_BACKOFF_BASE_S * 2 ** (attempt - 1)
                delay *= random.uniform(0.5, 1.0)  # noqa: S311 - jitter, not security
                left = budget - (time.monotonic() - started)
                if not retryable or delay >= left:
                    record_fatal_provider_error(code)
                    self.logger.error(  # noqa: TRY400 - the message can quote the request
                        "realtime_handshake_failed",
                        openai_request_id=_failed_handshake_request_id(exc),
                        error_code=code,
                        status=_handshake_status(exc),
                        attempts=attempt,
                        retryable=retryable,
                    )
                    raise RealtimeConnectError(code, _handshake_status(exc)) from exc
                self.logger.warning(
                    "realtime_handshake_retry",
                    openai_request_id=_failed_handshake_request_id(exc),
                    error_code=code,
                    status=_handshake_status(exc),
                    attempt=attempt,
                    delay_s=round(delay, 3),
                )
                await asyncio.sleep(delay)

    async def _configure_session(self) -> None:
        """Configure Realtime API session with agent settings and internal tools."""
        if not self.connection or not self.tool_registry:
            self.logger.warning(
                "session_config_skipped",
                has_connection=bool(self.connection),
                has_registry=bool(self.tool_registry),
            )
            return

        # Get tool definitions from registry
        # Both halves of the owner's selection: the integrations switched on and,
        # within each, the individual tools. Passing only the first offered a
        # caller every tool in a group the owner had narrowed to one.
        enabled_tools = self.agent_config.get("enabled_tools") or []
        enabled_tool_ids = self.agent_config.get("enabled_tool_ids") or None
        tools = self.tool_registry.get_all_tool_definitions(enabled_tools, enabled_tool_ids)
        self._allowed_tool_names = self.tool_registry.enabled_tool_names(
            enabled_tools, enabled_tool_ids
        )

        # Get workspace timezone if available
        workspace_timezone = "UTC"
        if self.workspace_id:
            from app.models.workspace import Workspace

            async with self._db_scope() as db:
                result = await db.execute(
                    select(Workspace).where(Workspace.id == self.workspace_id)
                )
                workspace = result.scalar_one_or_none()
            if workspace and workspace.settings:
                workspace_timezone = workspace.settings.get("timezone", "UTC")

        # Build instructions with language directive and timezone
        system_prompt = self.agent_config.get("system_prompt", "You are a helpful voice assistant.")
        language = self.agent_config.get("language", "en-US")
        # Default to marin for natural conversational tone
        voice = self.agent_config.get("voice", "marin")
        # The GA session has no temperature field; the agent's configured value
        # has nowhere to go and is deliberately not sent rather than sent and
        # silently ignored.
        instructions = build_instructions_with_language(
            system_prompt, language, timezone=workspace_timezone
        )

        # The GA session shape, which is not the beta one. This connection is on
        # the GA namespace (see _connect_realtime_api), and GA moved the audio
        # settings under `audio.input` / `audio.output`, renamed `modalities` to
        # `output_modalities`, requires `type`, and dropped `temperature`
        # entirely. Sending the beta shape here does not raise: `session.update`
        # casts rather than validates and `send` transforms rather than
        # validates, so the whole payload reaches the server, which rejects it
        # asynchronously as an `error` event. The session then keeps its
        # defaults — PCM16 at 24 kHz against a carrier sending 8 kHz mu-law, no
        # instructions and no tools — and `session.updated` never arrives, so
        # the greeting that waits on it never fires. A silent call with healthy
        # logs.
        #
        # `output_modalities` is audio alone: GA does not accept both, and the
        # transcript still arrives as response.output_audio_transcript.*, which
        # is the only text this code path consumes.
        transcription = input_transcription()
        session_config: dict[str, Any] = {
            "type": "realtime",
            "instructions": instructions,
            "output_modalities": ["audio"],
            "audio": {
                "input": {
                    # mu-law at 8 kHz, matching the PCMU the carrier streams.
                    "format": {"type": "audio/pcmu"},
                    **({"transcription": transcription} if transcription else {}),
                    # create_response is left at its default (true): the server
                    # starts a response when the caller stops talking. _ToolCalls
                    # (telephony_ws.py) depends on that: it drops a pending tool
                    # answer when the caller speaks, because that response will
                    # see the outputs. Changing this needs _ToolCalls revisited.
                    "turn_detection": {
                        "type": "server_vad",
                        "threshold": 0.5,
                        "prefix_padding_ms": 200,
                        "silence_duration_ms": 200,
                    },
                },
                "output": {
                    "format": {"type": "audio/pcmu"},
                    "voice": voice,
                    "speed": 1.1,  # 1.0 = normal, range 0.25-1.5
                },
            },
            "tools": tools,
            "tool_choice": "auto",
        }
        _assert_ga_session(session_config)

        self.logger.info("configuring_session", tool_count=len(tools), enabled_tools=enabled_tools)

        try:
            # Build session configuration using SDK
            await self.connection.session.update(session=session_config)

            self.logger.info(
                "session_configured",
                tool_count=len(tools),
            )

            # Store initial greeting for later - triggered after event loop starts
            # to avoid race condition where audio events arrive before listener is ready
            initial_greeting = self.agent_config.get("initial_greeting")
            if initial_greeting:
                self._pending_initial_greeting = initial_greeting
                self.logger.info(
                    "initial_greeting_pending",
                    greeting=initial_greeting[:50],
                )
        except Exception as e:
            log_exception(self.logger, "session_config_failed", e)
            raise

    async def handle_tool_call(self, tool_call: dict[str, Any]) -> dict[str, Any]:
        """Handle tool call from GPT Realtime by routing to internal tools.

        Args:
            tool_call: Tool call from GPT Realtime

        Returns:
            Tool result
        """
        if not self.tool_registry:
            return {"success": False, "error": "Tool registry not initialized"}

        tool_name = tool_call.get("name", "")
        arguments = tool_call.get("arguments", {})

        self.logger.info(
            "handling_tool_call",
            tool_name=tool_name,
            arguments=redact_arguments(arguments),
        )

        # The model is asked to pick from the tools it was offered, but what it
        # emits is driven by what the caller said. A name outside the offered
        # set is refused here rather than looked up in the whole registry.
        if self._allowed_tool_names is None:
            self._allowed_tool_names = self.tool_registry.enabled_tool_names(
                self.agent_config.get("enabled_tools") or [],
                self.agent_config.get("enabled_tool_ids") or None,
            )
        if tool_name not in self._allowed_tool_names:
            self.logger.warning("tool_call_refused_not_enabled", tool_name=tool_name)
            return {"success": False, "error": "That tool is not available on this call"}

        # Execute tool via internal tool registry
        # On its own short session: the call's other tools and the audio loop
        # share nothing with it, and the connection goes back to the pool when
        # the tool is done instead of when the call is.
        async with self._db_scope() as db:
            registry = self.tool_registry.with_db(db)
            try:
                result = await registry.execute_tool(tool_name, arguments)
            finally:
                # The bound registry builds its integration clients lazily and
                # is discarded with this call: close what it opened.
                await registry.close()

        return result

    async def process_realtime_events(self) -> None:
        """Process events from OpenAI Realtime API using official SDK.

        This is the main event loop that:
        1. Receives events from OpenAI
        2. Handles tool calls by routing to internal tool handlers
        3. Sends responses back to OpenAI
        """
        if not self.connection:
            raise RuntimeError("Realtime connection not established")

        tools = ToolAnswers(realtime_session=self, log=self.logger)
        try:
            async for event in self.connection:
                try:
                    event_type = event.type

                    self.logger.debug("realtime_event_received", event_type=event_type)

                    # Function/tool calls run beside this loop (see ToolAnswers).
                    await tools.handle(event)

                    # Audio deltas and transcripts are the client's to use; the
                    # server learns OpenAI's session id and logs its errors.
                    if event_type in ("error", "session.created"):
                        self.observe_event(event)

                except Exception as e:
                    log_exception(self.logger, "event_processing_error", e)

        except Exception as e:
            log_exception(self.logger, "realtime_event_loop_error", e)
            raise
        finally:
            await tools.cancel()

    def note_session_created(self, event: Any) -> None:
        """Record OpenAI's id for this session and bind it into every later log line."""
        session = getattr(event, "session", None)
        session_id = getattr(session, "id", None)
        if self.openai_session_id or not isinstance(session_id, str) or not session_id:
            return
        self.openai_session_id = session_id[:100]
        self.logger = self.logger.bind(openai_session_id=self.openai_session_id)
        self.logger.info("realtime_session_created", model=getattr(session, "model", None))

    def observe_event(self, event: Any) -> None:
        """Log what a server event says about the session (``session.created``, ``error``).

        For the loops that forward events and do not judge errors themselves;
        the phone bridge calls ``note_session_created`` and logs its own errors.
        """
        event_type = getattr(event, "type", None)
        if event_type == "session.created":
            self.note_session_created(event)
        elif event_type == "error":
            self.logger.error(
                "realtime_api_error",
                **provider_error_fields(event, self.openai_session_id),
            )

    async def handle_function_call_event(self, event: Any) -> dict[str, Any]:
        """Run a function call, send its output, and ask the model to answer.

        For a loop that handles one call at a time. A loop that can see several
        calls in one response, or that must keep reading events while a tool
        runs (the phone bridges), uses ``execute_function_call`` and asks for the
        answer itself with ``request_response``: Realtime allows one active
        response, so a ``response.create`` after each of two calls loses the
        second.
        """
        result = await self.execute_function_call(event)
        await self.request_response()
        return result

    async def request_response(self, event_id: str | None = None) -> None:
        """Ask the model to speak, once the outputs it is waiting for are in.

        ``event_id`` is echoed by the provider on an ``error`` event this
        request causes, so the caller can tell its own rejection from another's.
        """
        if self.connection:
            if event_id:
                await self.connection.response.create(event_id=event_id)
            else:
                await self.connection.response.create()

    async def execute_function_call(self, event: Any) -> dict[str, Any]:
        """Run a function call and send its ``function_call_output`` item.

        Sends no ``response.create``: the caller decides when the model answers.

        Args:
            event: Function call event from SDK

        Returns:
            Tool execution result with optional 'action' field for call control
        """
        call_id = event.call_id
        name = event.name

        # Parse arguments safely - GPT may send incomplete/malformed JSON
        try:
            arguments = (
                json.loads(event.arguments) if isinstance(event.arguments, str) else event.arguments
            )
        except json.JSONDecodeError as e:
            self.logger.warning(
                "function_call_json_parse_error",
                tool_call_id=call_id,
                tool_name=name,
                raw_arguments=describe_value(event.arguments),
                error=str(e),
            )
            # Return error to GPT so it can retry; the record is written after, so a
            # slow database never delays the reply.
            try:
                if self.connection:
                    await self.connection.conversation.item.create(
                        item={
                            "type": "function_call_output",
                            "call_id": call_id,
                            "output": json.dumps(
                                {"success": False, "error": "Invalid JSON arguments"}
                            ),
                        }
                    )
            finally:
                await record_tool_event(
                    self._recording_scope,
                    self.call_context,
                    tool_name=name,
                    arguments={"_unparsed": describe_value(event.arguments)},
                    result={"success": False, "error": "Invalid JSON arguments"},
                    started_at=datetime.now(UTC),
                    duration_ms=0,
                )
            return {"success": False, "error": "Invalid JSON arguments"}

        # Recorded exactly once per execution, here: every channel's tools (the
        # phone bridges' concurrent tasks included) come through this function.
        started_wall = datetime.now(UTC)
        started_mono = time.monotonic()
        raised: BaseException | None = None
        result: dict[str, Any] = {}
        try:
            # Execute tool via internal tool registry
            # The tool as a whole: a stuck CRM must not leave the caller in dead air, and a
            # result the model never got is a result it cannot tell them about.
            try:
                result = await asyncio.wait_for(
                    self.handle_tool_call({"name": name, "arguments": arguments}),
                    timeout=settings.TOOL_CALL_TIMEOUT_S,
                )
            except TimeoutError:
                self.logger.error(  # noqa: TRY400 - a timeout has no traceback worth keeping
                    "tool_call_timeout",
                    tool_call_id=call_id,
                    tool_name=name,
                    timeout_s=settings.TOOL_CALL_TIMEOUT_S,
                )
                # Never success: the tool was cancelled part-way, so whether it
                # took effect is unknown and the model must not say it did.
                result = {
                    "success": False,
                    "error": (
                        "The action timed out and may not have completed. Tell the caller "
                        "you could not complete it; do not say it was done."
                    ),
                }
            except Exception as e:
                # Not a timeout and not a cancel: the tool broke. The model is
                # waiting on this call's output, so it gets one that says so.
                log_exception(
                    self.logger, "tool_call_failed", e, tool_call_id=call_id, tool_name=name
                )
                result = {
                    "success": False,
                    "error": (
                        "The action failed and may not have completed. Tell the caller "
                        "you could not complete it; do not say it was done."
                    ),
                }

            # Send result back using SDK
            if self.connection:
                await self.connection.conversation.item.create(
                    item={
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": json.dumps(result),
                    }
                )
        except asyncio.CancelledError as exc:
            # A hang-up mid-tool: whether it took effect is unknown, so not ok.
            raised = exc
            raise
        finally:
            # Never raises; written after the output has gone to the model.
            await record_tool_event(
                self._recording_scope,
                self.call_context,
                tool_name=name,
                arguments=arguments,
                result=result,
                exception=raised,
                started_at=started_wall,
                duration_ms=(time.monotonic() - started_mono) * 1000.0,
            )

        self.logger.info(
            "function_call_completed",
            tool_call_id=call_id,
            tool_name=name,
            success=result.get("success"),
            action=result.get("action"),
        )

        return result

    async def trigger_initial_greeting(self) -> bool:
        """Trigger the initial greeting if one is pending.

        This should be called AFTER the event listener has started to avoid
        race conditions where audio events arrive before the listener is ready.

        Returns:
            True if greeting was triggered, False if no greeting pending or already triggered
        """
        if not self._pending_initial_greeting or self._greeting_triggered:
            return False

        if not self.connection:
            self.logger.warning("cannot_trigger_greeting_no_connection")
            return False

        self._greeting_triggered = True
        greeting = self._pending_initial_greeting

        self.logger.info("triggering_initial_greeting", greeting=greeting[:50])

        try:
            # Clear any buffered input audio to prevent line noise from
            # triggering VAD and cancelling the greeting response
            await self.connection.input_audio_buffer.clear()

            # Standard OpenAI Realtime pattern:
            # 1. Create a conversation item with the prompt
            # 2. Call response.create() to trigger the response
            # This follows the official OpenAI examples
            await self.connection.conversation.item.create(
                item={
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "input_text",
                            "text": f"[Call connected. Say this greeting now: {greeting}]",
                        }
                    ],
                }
            )
            # Trigger response generation (no parameters needed)
            await self.connection.response.create()
            return True
        except Exception as e:
            log_exception(self.logger, "initial_greeting_failed", e)
            return False

    async def send_audio(self, audio_data: bytes) -> None:
        """Send audio input to GPT Realtime using SDK.

        Args:
            audio_data: PCM16 audio data (raw bytes)
        """
        if not self.connection:
            self.logger.error("send_audio_failed_no_connection")
            return

        try:
            import base64

            # Convert raw bytes to base64 string as required by OpenAI Realtime API
            audio_base64 = base64.b64encode(audio_data).decode("utf-8")

            # Use SDK's input_audio_buffer.append method
            await self.connection.input_audio_buffer.append(audio=audio_base64)
            self.logger.debug(
                "audio_sent_to_realtime",
                size_bytes=len(audio_data),
                base64_length=len(audio_base64),
            )
        except Exception as e:
            log_exception(self.logger, "send_audio_error", e)

    def _admit_transcript_text(self, role: str, text: str) -> None:
        """Keep ``text`` as an entry while the budget allows; count what it drops.

        The budget is spent on the rendered line, label and separator included,
        so the cap holds for the text that is stored and nothing downstream has
        to cut it a second time.
        """
        text = text.strip()
        if not text:
            return
        overhead = len(_ROLE_LABELS[role]) + (2 if self._transcript_entries else 0)
        room = max(TRANSCRIPT_MAX_CHARS - MARKER_RESERVE - self._transcript_chars - overhead, 0)
        kept = text[:room]
        self._transcript_omitted += len(text) - len(kept)
        if kept:
            self._transcript_entries.append(TranscriptEntry(role=role, content=kept))
            self._transcript_chars += overhead + len(kept)
        if len(kept) < len(text) and not self._transcript_cap_logged:
            self._transcript_cap_logged = True  # once a session, not once an entry
            self.logger.warning(
                "transcript_cap_reached", cap=TRANSCRIPT_MAX_CHARS, omitted=self._transcript_omitted
            )

    def add_user_transcript(self, text: str) -> None:
        """Add a user transcript entry.

        Args:
            text: Transcribed user speech
        """
        self._admit_transcript_text("user", text)

    def add_assistant_transcript(self, text: str) -> None:
        """Add an assistant transcript entry.

        Args:
            text: Assistant response text
        """
        self._admit_transcript_text("assistant", text)

    def accumulate_assistant_text(self, delta: str) -> None:
        """Accumulate assistant text delta for transcript.

        Args:
            delta: Text delta from response.text.delta event
        """
        # One response is held in memory until it is flushed; it may not outgrow
        # what the transcript could still keep.
        room = max(
            TRANSCRIPT_MAX_CHARS
            - MARKER_RESERVE
            - self._transcript_chars
            - len(self._current_assistant_text),
            0,
        )
        self._current_assistant_text += delta[:room]
        self._transcript_omitted += len(delta) - len(delta[:room])

    def flush_assistant_text(self) -> None:
        """Flush accumulated assistant text to transcript."""
        if self._current_assistant_text.strip():
            self.add_assistant_transcript(self._current_assistant_text)
        self._current_assistant_text = ""

    def get_transcript(self) -> str:
        """Get the full transcript as formatted text.

        Returns:
            Formatted transcript string
        """
        lines = []
        for entry in self._transcript_entries:
            lines.append(f"{_ROLE_LABELS[entry.role]}{entry.content}")
        if self._transcript_omitted:
            lines.append(truncation_marker(self._transcript_omitted))
        return "\n\n".join(lines)

    def get_transcript_entries(self) -> list[dict[str, str]]:
        """Get transcript entries as list of dicts.

        Returns:
            List of transcript entry dictionaries
        """
        return [entry.to_dict() for entry in self._transcript_entries]

    async def cleanup(self) -> None:
        """Cleanup resources."""
        self.logger.info("gpt_realtime_session_cleanup_started")

        # Flush any remaining assistant text
        self.flush_assistant_text()

        # Close Realtime connection
        if self.connection:
            try:
                # Try close() method first (if available)
                if hasattr(self.connection, "close"):
                    await self.connection.close()
                # Otherwise try aclose() for async generators
                elif hasattr(self.connection, "aclose"):
                    await self.connection.aclose()
                self.logger.info("realtime_connection_closed")
            except Exception as e:
                self.logger.warning("connection_close_failed", error=scrub_text(e))

        # Cleanup tool registry
        if self.tool_registry:
            # No cleanup needed for internal tools
            pass

        self.logger.info(
            "gpt_realtime_session_cleanup_completed",
            transcript_entries=len(self._transcript_entries),
        )

    async def __aenter__(self) -> Self:
        """Async context manager entry."""
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: types.TracebackType | None,
    ) -> None:
        """Async context manager exit."""
        await self.cleanup()
