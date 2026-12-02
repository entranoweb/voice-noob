"""Public embed API routes for embeddable voice widgets.

These endpoints are public by design: an anonymous visitor on a customer's site
talks to that customer's agent. What protects the agent's owner
(``app.core.embed_session`` has the reasoning):

- the embedding site is checked against the agent's allowed domains before a
  session is minted, and an agent with no allowed domains can be embedded by no
  other site;
- every call after that carries a signed, short-lived session token bound to the
  agent and to the site it was minted for;
- each endpoint is rate limited, per address and per session;
- a session has a hard maximum length;
- tools run only when the agent's owner has allowed them for embedded sessions.
"""

import asyncio
import contextlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
)
from pydantic import BaseModel, Field
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.integrations import get_workspace_integrations
from app.core.auth import user_id_to_uuid
from app.core.config import settings
from app.core.embed_key_limit import release_embed_key, reserve_embed_key
from app.core.embed_session import (
    EMBED_SESSION_BUSY,
    EMBED_SESSION_EXPIRED,
    EMBED_SESSION_REJECTED,
    EmbedSessionCheck,
    embedding_site,
    frame_ancestors,
    mint_embed_session,
    session_rate_key,
    site_allowed,
    tools_allowed,
    verify_embed_session,
)
from app.core.embed_session_limit import (
    SessionSlot,
    acquire_session_slot,
    release_session_slot,
    release_session_slot_by_id,
)
from app.core.limiter import limiter, require_rate_limit_store
from app.core.limits import (
    MAX_DURATION_SECONDS,
    SHORT_TEXT_MAX_CHARS,
    TRANSCRIPT_MAX_CHARS,
    BoundedDict,
    truncate_with_marker,
)
from app.core.log_redaction import log_exception
from app.core.ownership import agent_workspace_id
from app.core.safe_errors import provider_unreachable, tool_failure
from app.core.stream_token_use import claim_stream_token
from app.db.session import DbScope, get_db, get_db_scope
from app.models.agent import Agent
from app.models.workspace import Workspace
from app.services.end_call import EndCallSession, end_when_agent_hangs_up
from app.services.gpt_realtime import GPTRealtimeSession, RealtimeConnectError
from app.services.realtime_models import (
    ClientSecretError,
    input_transcription,
    parse_client_secret,
    post_client_secret,
    provider_error_message,
    realtime_model_for_tier,
)
from app.services.tool_answers import ToolAnswers

router = APIRouter(prefix="/api/public/embed", tags=["public-embed"])
# What an anonymous visitor is told when the model cannot be reached. The
# specific cause (a refused key, a spent quota) is the owner's to read on the
# call record, not a stranger's to learn from the widget.
EMBED_UNAVAILABLE_TEXT = "This assistant is unavailable right now. Please try again later."

ws_router = APIRouter(prefix="/ws/public/embed", tags=["public-embed-ws"])
logger = structlog.get_logger()


def _session_key(request: Request) -> str:
    """Rate-limit key for the session a request presents (never the token itself)."""
    return session_rate_key(request.headers.get("x-embed-session"))


class EmbedConfigResponse(BaseModel):
    """Public agent configuration for widget initialization."""

    public_id: str
    name: str
    greeting_message: str
    button_text: str
    theme: str
    position: str
    primary_color: str
    language: str
    voice: str


class EmbedSessionResponse(BaseModel):
    """Response for session creation."""

    session_id: str
    expires_at: str
    websocket_url: str


def _require_allowed_site(
    origin: str | None, parent_origin: str | None, agent: Agent, log: Any
) -> str:
    """The site this request is embedded in, or 403 if it may not embed the agent."""
    site = embedding_site(origin, parent_origin)
    if not site_allowed(site, agent.allowed_domains):
        log.warning("origin_not_allowed", site=site, allowed=agent.allowed_domains)
        raise HTTPException(status_code=403, detail="Origin not allowed")
    return site


def _require_session(
    token: str | None, origin: str | None, parent_origin: str | None, agent: Agent, log: Any
) -> EmbedSessionCheck:
    """The live session this request belongs to, or 401.

    The site is recomputed from this request and is part of what the token
    signs, so a token minted for one site is refused from another without a
    second allow-list lookup.
    """
    site = embedding_site(origin, parent_origin)
    check = verify_embed_session(token, agent_id=str(agent.id), site=site)
    if not check.ok:
        log.warning("embed_session_rejected", reason=check.verdict.value, site=site)
        raise HTTPException(status_code=401, detail="Embed session missing, expired or invalid")
    return check


def embed_model_session_config(
    *, model: str, voice: str, instructions: str, tools: list[dict[str, Any]]
) -> dict[str, Any]:
    """The session this server asks the model provider to mint for a widget.

    The instructions and tools are fixed here, server to server. The browser
    receives the short-lived client secret for the session and nothing that
    describes how the agent was told to behave.
    """
    audio_input: dict[str, Any] = {
        "turn_detection": {
            "type": "server_vad",
            "threshold": 0.5,
            "prefix_padding_ms": 300,
            "silence_duration_ms": 200,
        },
    }
    if (transcription := input_transcription(webrtc=True)) is not None:
        audio_input["transcription"] = transcription
    # The GA session shape, as `/v1/realtime/client_secrets` takes it: audio
    # settings under `audio.input` / `audio.output`, and `type` required.
    config: dict[str, Any] = {
        "type": "realtime",
        "model": model,
        "output_modalities": ["audio"],
        "instructions": instructions,
        "audio": {"input": audio_input, "output": {"voice": voice}},
    }
    if tools:
        config["tools"] = tools
        config["tool_choice"] = "auto"
    return config


async def get_agent_by_public_id(
    public_id: str,
    db: AsyncSession,
) -> Agent | None:
    """Get agent by public ID."""
    result = await db.execute(select(Agent).where(Agent.public_id == public_id))
    return result.scalar_one_or_none()


@router.get("/{public_id}/config", response_model=EmbedConfigResponse)
@limiter.limit("60/minute")
async def get_embed_config(
    public_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
) -> EmbedConfigResponse:
    """Get public agent configuration for widget initialization.

    This endpoint returns only the information needed to render the widget.
    It does NOT expose sensitive data like system prompts or API keys.
    """
    log = logger.bind(endpoint="embed_config", public_id=public_id, origin=origin)

    # Get agent
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        log.warning("agent_not_found")
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.embed_enabled:
        log.warning("embed_disabled")
        raise HTTPException(status_code=403, detail="Embedding is disabled for this agent")

    if not agent.is_active:
        log.warning("agent_inactive")
        raise HTTPException(status_code=403, detail="Agent is not active")

    _require_allowed_site(origin, x_embed_parent_origin, agent, log)

    # Extract embed settings with defaults
    embed_settings = agent.embed_settings or {}

    log.info("config_returned")

    return EmbedConfigResponse(
        public_id=public_id,
        name=agent.name,
        greeting_message=embed_settings.get("greeting_message", "Hi! How can I help you today?"),
        button_text=embed_settings.get("button_text", "Talk to us"),
        theme=embed_settings.get("theme", "auto"),
        position=embed_settings.get("position", "bottom-right"),
        primary_color=embed_settings.get("primary_color", "#6366f1"),
        language=agent.language,
        voice=agent.voice,
    )


class EmbedFramePolicyResponse(BaseModel):
    """Which sites may put the widget page in a frame."""

    frame_ancestors: str


@router.get("/{public_id}/frame-policy", response_model=EmbedFramePolicyResponse)
@limiter.limit("600/minute")
async def get_embed_frame_policy(
    public_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> EmbedFramePolicyResponse:
    """The ``frame-ancestors`` value for this agent's widget page.

    Asked for by the web app's own server each time it serves the widget page,
    which sends the answer as that page's Content-Security-Policy. The browser
    then refuses to draw the page inside a site the agent's owner did not list,
    whatever the framing site's scripts claim about themselves.

    An agent that does not exist, is inactive or is not embeddable gets the same
    answer as one with an empty allow-list: this deployment's own pages only.
    Nothing here is secret; the value is sent to every browser that loads the
    widget.
    """
    agent = await get_agent_by_public_id(public_id, db)
    if not agent or not agent.embed_enabled or not agent.is_active:
        return EmbedFramePolicyResponse(frame_ancestors=frame_ancestors(None, embeddable=False))
    return EmbedFramePolicyResponse(frame_ancestors=frame_ancestors(agent.allowed_domains))


@router.post(
    "/{public_id}/session",
    response_model=EmbedSessionResponse,
    dependencies=[Depends(require_rate_limit_store)],
)
@limiter.limit("10/minute")
async def create_embed_session(
    public_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
) -> EmbedSessionResponse:
    """Create an ephemeral session for WebRTC/WebSocket connection.

    This creates a short-lived session token that can be used to
    establish a voice connection. The token expires after 5 minutes.
    """
    log = logger.bind(endpoint="embed_session", public_id=public_id, origin=origin)

    # Get agent
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        log.warning("agent_not_found")
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.embed_enabled:
        log.warning("embed_disabled")
        raise HTTPException(status_code=403, detail="Embedding is disabled for this agent")

    if not agent.is_active:
        log.warning("agent_inactive")
        raise HTTPException(status_code=403, detail="Agent is not active")

    site = _require_allowed_site(origin, x_embed_parent_origin, agent, log)

    # A signed session, bound to this agent and to the site it is embedded in.
    # Nothing is stored: the token is its own proof, so it works the same on
    # every worker and survives a restart.
    session = mint_embed_session(agent_id=str(agent.id), site=site)
    expires_at = datetime.now(UTC) + timedelta(seconds=session.expires_in)
    ws_url = f"/ws/public/embed/{public_id}?session={session.token}"

    log.info("session_created", session_id=session.session_id[:8], site=site)

    return EmbedSessionResponse(
        session_id=session.token,
        expires_at=expires_at.isoformat(),
        websocket_url=ws_url,
    )


async def _get_embed_agent_context(
    websocket: WebSocket,
    public_id: str,
    db: AsyncSession,
    log: Any,
) -> tuple[Agent, uuid.UUID, int] | None:
    """Load the agent and its workspace for an already-authenticated embed socket.

    Returns (agent, workspace_id, user_id_int) or None once the socket is closed.
    """
    agent = await get_agent_by_public_id(public_id, db)
    if not agent or not agent.embed_enabled or not agent.is_active:
        await websocket.send_json({"type": "error", "error": "Agent not available"})
        await websocket.close(code=4003)
        return None

    log.info("agent_loaded", agent_name=agent.name, tier=agent.pricing_tier)

    workspace_id = await agent_workspace_id(db, agent)

    if workspace_id is None:
        log.warning("no_workspace_for_agent")
        await websocket.send_json({"type": "error", "error": "Agent not configured properly"})
        await websocket.close(code=4000)
        return None

    return agent, workspace_id, agent.user_id


def _socket_client_ip(websocket: WebSocket) -> str:
    """The visitor's address as the HTTP rate limiter sees it (``request.client``)."""
    return websocket.client.host if websocket.client else "unknown"


async def _admit_embed_socket(
    websocket: WebSocket, public_id: str, session: str | None, db: AsyncSession, log: Any
) -> tuple[int, SessionSlot] | None:
    """Decide, before the socket is accepted, whether this session may connect.

    Returns the session's expiry (unix seconds) and the concurrency slot it holds,
    which the caller must release, or None after refusing. Refusal
    happens on the handshake, so an unauthenticated client never holds an open
    socket and no model session is ever started for it.
    """
    agent = await get_agent_by_public_id(public_id, db)
    if not agent or not agent.embed_enabled or not agent.is_active:
        await websocket.close(code=4004)
        return None

    site = embedding_site(
        websocket.headers.get("origin"), websocket.query_params.get("parent_origin")
    )
    check = verify_embed_session(session, agent_id=str(agent.id), site=site)
    if not check.ok:
        log.warning("embed_socket_session_rejected", reason=check.verdict.value, site=site)
        await websocket.close(code=EMBED_SESSION_REJECTED)
        return None

    # One socket per session: without this a single minted session opens as many
    # model sessions as its holder cares to, each billed to the agent's owner.
    claim = await claim_stream_token(
        session or "", ttl_seconds=int(settings.EMBED_SESSION_MAX_SECONDS)
    )
    if not claim.ok:
        log.warning("embed_socket_session_rejected", reason=claim.value, site=site)
        await websocket.close(code=EMBED_SESSION_REJECTED)
        return None

    # The cap on sockets open at once, per visitor and per agent. Taken last, so
    # a socket refused above never holds a slot, and held until the caller's
    # `finally` gives it back; a slot that is never given back lapses with the
    # session's own maximum length.
    slot = await acquire_session_slot(
        str(agent.id),
        _socket_client_ip(websocket),
        lapse_in=check.expires_at - time.time(),
    )
    if not slot.allowed:
        log.warning(
            "embed_session_cap_reached",
            agent_id=str(agent.id),
            scope=slot.scope or "store_unavailable",
            limit=slot.limit,
            client_hash=slot.client_hash,
        )
        await websocket.close(code=EMBED_SESSION_BUSY)
        return None

    # No await sits between here and the caller's `try`, so a cancellation cannot
    # land in the gap; a task cancelled inside acquire_session_slot itself takes
    # its own slot back out there.
    return check.expires_at, slot


@ws_router.websocket("/{public_id}")
async def embed_websocket(
    websocket: WebSocket,
    public_id: str,
    session: str | None = None,
    db: AsyncSession = Depends(get_db),
    db_scope: DbScope = Depends(get_db_scope),
) -> None:
    """Public WebSocket endpoint for embed voice streaming.

    ``db`` serves the admission checks and the agent load only and is released
    before the model session opens: a conversation lasts minutes and a session
    that has run a statement holds a pooled connection until it is closed.
    ``db_scope`` opens the short sessions the model session itself needs.
    """
    ws_session_id = str(uuid.uuid4())
    log = logger.bind(endpoint="embed_websocket", public_id=public_id, ws_session_id=ws_session_id)

    admitted = await _admit_embed_socket(websocket, public_id, session, db, log)
    if admitted is None:
        return
    expires_at, slot = admitted

    try:
        await _serve_embed_socket(
            websocket, public_id, expires_at, db, db_scope, log, ws_session_id
        )
    finally:
        # Every exit: normal close, error, expiry, client disconnect, and a
        # cancelled task at shutdown (the shield lets the release finish).
        await asyncio.shield(release_session_slot(slot))


async def _serve_embed_socket(
    websocket: WebSocket,
    public_id: str,
    expires_at: int,
    db: AsyncSession,
    db_scope: DbScope,
    log: Any,
    ws_session_id: str,
) -> None:
    await websocket.accept()
    log.info("websocket_connected")

    try:
        context = await _get_embed_agent_context(websocket, public_id, db, log)
        if not context:
            return

        agent, workspace_id, user_id_int = context
        agent_config = {
            "system_prompt": agent.system_prompt,
            # No tool definitions reach the model unless the owner allowed tools
            # for embedded sessions, so there is nothing for it to call.
            "enabled_tools": agent.enabled_tools if tools_allowed(agent.embed_settings) else [],
            # The owner's per-integration tool selection, as on a phone call: the
            # session offers and runs only those tools, not the whole integration.
            "enabled_tool_ids": agent.enabled_tool_ids,
            "language": agent.language,
            "voice": agent.voice or "shimmer",
            "pricing_tier": agent.pricing_tier,
        }

        # Everything read from the database is in hand. Release the connection
        # now: the conversation below lasts minutes and must not hold one.
        await db.close()

        if agent.pricing_tier in ("premium", "premium-mini"):
            async with GPTRealtimeSession(
                db=None,
                db_scope=db_scope,
                user_id=user_id_int,
                agent_config=agent_config,
                session_id=ws_session_id,
                workspace_id=workspace_id,
                call_id=ws_session_id,
            ) as realtime_session:
                await websocket.send_json(
                    {
                        "type": "session.ready",
                        "session_id": ws_session_id,
                        "agent": {"name": agent.name, "voice": agent.voice},
                    }
                )
                # The session ends when its token does, whatever either side is
                # doing: this is the hard cap on what one session can cost.
                remaining = max(1.0, expires_at - time.time())
                try:
                    async with asyncio.timeout(remaining):
                        await _bridge_embed_streams(websocket, realtime_session, log)
                except TimeoutError:
                    log.info("embed_session_max_length_reached")
                    with contextlib.suppress(Exception):
                        await websocket.close(
                            code=EMBED_SESSION_EXPIRED, reason="Session time limit reached"
                        )
        else:
            await websocket.send_json(
                {"type": "error", "error": "Voice chat requires Premium tier agent"}
            )
            await websocket.close(code=4002)

    except WebSocketDisconnect:
        log.info("websocket_disconnected")
    except RealtimeConnectError as e:
        log.error("embed_realtime_unavailable", error_code=e.code, status=e.status)  # noqa: TRY400
        with contextlib.suppress(Exception):
            await websocket.send_json({"type": "error", "error": EMBED_UNAVAILABLE_TEXT})
    except Exception as e:
        log.exception("websocket_error", error=str(e))
        with contextlib.suppress(Exception):
            await websocket.send_json({"type": "error", "error": "Internal error"})
    finally:
        with contextlib.suppress(Exception):
            await websocket.close()
        log.info("websocket_closed")


async def _bridge_embed_streams(  # noqa: PLR0915
    client_ws: WebSocket,
    realtime_session: GPTRealtimeSession,
    logger: Any,
) -> None:
    """Bridge audio streams between embed client and GPT Realtime."""
    end_call = EndCallSession(realtime_session, log=logger)

    async def client_to_realtime() -> None:
        """Forward messages from client to GPT Realtime."""
        try:
            while True:
                message = await client_ws.receive()

                if message["type"] == "websocket.disconnect":
                    logger.info("client_initiated_disconnect")
                    break

                if message["type"] == "websocket.receive":
                    if "bytes" in message:
                        await realtime_session.send_audio(message["bytes"])
                    elif "text" in message:
                        try:
                            data = json.loads(message["text"])
                            logger.debug("client_event", event_type=data.get("type"))
                        except json.JSONDecodeError:
                            continue

        except WebSocketDisconnect:
            logger.info("client_disconnected")
        except Exception as e:
            logger.exception("client_to_realtime_error", error=str(e))

    async def realtime_to_client() -> None:
        """Forward messages from GPT Realtime to client."""
        tools = ToolAnswers(realtime_session=end_call, log=logger)  # type: ignore[arg-type]
        try:
            if not realtime_session.connection:
                logger.error("no_realtime_connection")
                return

            logger.info("starting_realtime_to_client_loop")
            async for event in realtime_session.connection:
                try:
                    event_type = event.type

                    # Log non-audio events (audio deltas are too frequent)
                    if event_type != "response.output_audio.delta":
                        logger.info("realtime_event", event_type=event_type)
                    else:
                        logger.debug("audio_delta_received")
                    realtime_session.observe_event(event)
                    end_call.observe(event)

                    # Handle tool calls internally
                    # Beside this loop: a slow tool must not hold the events behind it.
                    await tools.handle(event)

                    # Forward events to client
                    await client_ws.send_json(
                        {
                            "type": event_type,
                            "event": event.model_dump() if hasattr(event, "model_dump") else {},
                        }
                    )
                    logger.debug("event_forwarded", event_type=event_type)

                except Exception as e:
                    logger.exception("event_forward_error", error=str(e))

        except Exception as e:
            logger.exception("realtime_to_client_error", error=str(e))
        finally:
            await tools.cancel()

    # Run both directions concurrently; the agent's end_call ends both.
    work = [
        asyncio.create_task(client_to_realtime(), name="client_to_realtime"),
        asyncio.create_task(realtime_to_client(), name="realtime_to_client"),
    ]
    await end_when_agent_hangs_up(client_ws, end_call, work, log=logger)


async def _take_token_lease(
    agent: Agent, request: Request, embed_session: Any, decision: Any, log: Any
) -> SessionSlot:
    """The concurrency lease for a key about to be minted, or 429/503.

    The hourly count bounds how many keys are minted; this bounds how many
    sessions run at once. It is named by the embed session id so the widget can end
    it (``POST /{id}/end``), and lapses by itself after the longest a session may
    run plus the key's own start window, because nothing at the provider ends a
    WebRTC session for us. A refusal gives the hourly count back.
    """
    lease = await acquire_session_slot(
        str(agent.id),
        get_remote_address(request),
        lapse_in=embed_session.expires_in + settings.EMBED_KEY_TTL_SECONDS,
        slot_id=embed_session.session_id,
    )
    if lease.allowed:
        return lease
    await release_embed_key(decision)
    if lease.store_unavailable:
        raise HTTPException(
            status_code=503,
            detail="Voice sessions are temporarily unavailable. Try again shortly.",
            headers={"Retry-After": "15"},
        )
    log.warning(
        "embed_session_cap_reached",
        agent_id=str(agent.id),
        scope=lease.scope,
        limit=lease.limit,
        client_hash=lease.client_hash,
    )
    detail = (
        "Too many voice conversations are open from your connection. "
        "Close one, or try again shortly."
        if lease.scope == "ip"
        else "This voice assistant is busy right now. Please try again shortly."
    )
    raise HTTPException(
        status_code=429, detail=detail, headers={"Retry-After": str(lease.retry_after)}
    )


async def _give_back(decision: Any, lease: SessionSlot) -> None:
    """Undo both counts of a key that was not minted."""
    await release_embed_key(decision)
    await release_session_slot(lease)


class EndSessionRequest(BaseModel):
    """The widget's own session token, in the body because a beacon sets no headers."""

    session_token: str = Field(max_length=SHORT_TEXT_MAX_CHARS * 4)
    # The site around the widget iframe, which a beacon cannot send as a header.
    parent_origin: str | None = Field(default=None, max_length=SHORT_TEXT_MAX_CHARS)


@router.post("/{public_id}/end", status_code=204)
@limiter.limit("60/minute")
async def end_embed_session(
    public_id: str,
    end: EndSessionRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
) -> Response:
    """Free the concurrency lease of a widget session that has ended.

    Called on hang-up and on page hide (``navigator.sendBeacon``). It only gives a
    slot back to the visitor who holds the session token; a lease the widget never
    ends lapses on its own. It does not stop a session at the provider.
    """
    log = logger.bind(endpoint="embed_end", public_id=public_id, origin=origin)
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    check = _require_session(
        end.session_token, origin, x_embed_parent_origin or end.parent_origin, agent, log
    )
    released = await release_session_slot_by_id(str(agent.id), check.session_id)
    log.info("embed_session_lease_ended", found=released)
    return Response(status_code=204)


@router.post("/{public_id}/token", dependencies=[Depends(require_rate_limit_store)])
@limiter.limit("10/minute")
async def get_embed_ephemeral_token(  # noqa: PLR0912, PLR0915
    public_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
    x_embed_session: str | None = Header(None),
) -> dict[str, Any]:
    """Get an ephemeral token for OpenAI Realtime API WebRTC connection.

    This public endpoint allows embed widgets to establish direct WebRTC
    connections to OpenAI without proxying through the backend.

    Security:
    - Origin validation against allowed domains
    - Rate limiting (inherited from router)
    - Short-lived key (``EMBED_KEY_TTL_SECONDS``, 60 by default): OpenAI will
      not accept it to start a session after that. OpenAI lets one key start
      several sessions inside that window; that is not enforceable here.
    - One key per embed session: a request presenting a live session token is
      refused, so a session cannot ask again for itself.
    - Per-address and per-agent hourly ceilings on keys minted (``EMBED_KEYS_PER_AGENT_PER_HOUR``),
      (``EMBED_KEYS_PER_IP_PER_AGENT_PER_HOUR`` and
      ``EMBED_KEYS_PER_AGENT_PER_HOUR``): 429 with Retry-After, counted in Redis;
      503 if Redis is down.
    - A client that omits the session header is limited only by the key's
      expiry and those two hourly caps.
    """
    import httpx

    from app.api.settings import get_user_api_keys
    from app.services.gpt_realtime import build_instructions_with_language

    log = logger.bind(endpoint="embed_token", public_id=public_id, origin=origin)

    # Get agent
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        log.warning("agent_not_found")
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.embed_enabled:
        log.warning("embed_disabled")
        raise HTTPException(status_code=403, detail="Embedding is disabled for this agent")

    if not agent.is_active:
        log.warning("agent_inactive")
        raise HTTPException(status_code=403, detail="Agent is not active")

    site = _require_allowed_site(origin, x_embed_parent_origin, agent, log)

    # A session that already holds a key does not get another. A client that
    # leaves the header off is a new session and goes through the hourly count.
    if (
        x_embed_session
        and verify_embed_session(x_embed_session, agent_id=str(agent.id), site=site).ok
    ):
        log.warning("embed_key_second_mint_refused")
        raise HTTPException(
            status_code=409,
            detail="This session already has a key. Start a new session to get another.",
        )

    # Check premium tier
    if agent.pricing_tier not in ("premium", "premium-mini"):
        raise HTTPException(
            status_code=400, detail="WebRTC Realtime only available for Premium tier agents"
        )

    # Get workspace for API key lookup
    workspace_id = await agent_workspace_id(db, agent)

    if workspace_id is None:
        log.warning("no_workspace_for_agent")
        raise HTTPException(status_code=500, detail="Agent not configured properly")

    # Get OpenAI API key - agent.user_id is now directly the integer user ID
    user_uuid = user_id_to_uuid(agent.user_id)
    user_settings = await get_user_api_keys(user_uuid, db, workspace_id=workspace_id)

    # Strictly use workspace API key - no fallback to global key for billing isolation
    if not user_settings or not user_settings.openai_api_key:
        log.warning("workspace_missing_openai_key", workspace_id=str(workspace_id))
        raise HTTPException(
            status_code=400,
            detail="OpenAI API key not configured for this workspace. Please add it in Settings > Workspace API Keys.",
        )
    api_key = user_settings.openai_api_key
    log.info("using_workspace_openai_key")

    # Determine model based on tier
    realtime_model = realtime_model_for_tier(agent.pricing_tier)

    # Everything the model session needs is decided here and sent to the model
    # provider by this server when the session is minted. The agent's
    # instructions used to be returned to the browser so the page could send
    # them on itself, which handed the owner's system prompt to anyone who asked
    # this endpoint for a token.
    ws_query_result = await db.execute(select(Workspace).where(Workspace.id == workspace_id))
    ws_obj = ws_query_result.scalar_one_or_none()
    workspace_timezone = (
        ws_obj.settings.get("timezone", "UTC") if ws_obj and ws_obj.settings else "UTC"
    )
    instructions = build_instructions_with_language(
        agent.system_prompt or "You are a helpful voice assistant.",
        agent.language,
        timezone=workspace_timezone,
    )

    # Tool definitions exist only when the owner has allowed tools for embedded
    # sessions; /tool-call refuses on the same rule. Execution still happens
    # through /tool-call, with the owner's credentials, never in the browser.
    from app.services.tools.registry import ToolRegistry

    integrations = await get_workspace_integrations(
        user_id_to_uuid(agent.user_id), workspace_id, db
    )
    tool_registry = ToolRegistry(
        db=db,
        user_id=agent.user_id,
        integrations=integrations,
        workspace_id=workspace_id,
    )
    tools = (
        tool_registry.get_all_tool_definitions(agent.enabled_tools or [], agent.enabled_tool_ids)
        if tools_allowed(agent.embed_settings)
        else []
    )
    log.info(
        "tools_prepared",
        tool_count=len(tools),
        enabled_tools=agent.enabled_tools,
        enabled_tool_ids=agent.enabled_tool_ids,
        tool_names=[t.get("name") for t in tools],
    )

    agent_voice = agent.voice or "marin"
    session_config = embed_model_session_config(
        model=realtime_model, voice=agent_voice, instructions=instructions, tools=tools
    )

    # Everything that could refuse the request has run; this is the spend.
    decision = await reserve_embed_key(str(agent.id), get_remote_address(request))
    if not decision.allowed:
        if decision.store_unavailable:
            raise HTTPException(
                status_code=503,
                detail="Voice sessions are temporarily unavailable. Try again shortly.",
                headers={"Retry-After": str(decision.retry_after)},
            )
        # Per agent in the log, so the owner can see when to raise the limit.
        # The visitor is a hash, never the address.
        log.warning(
            "embed_key_hourly_limit_reached",
            agent_id=str(agent.id),
            scope=decision.scope,
            limit=decision.limit,
            client_hash=decision.client_hash,
        )
        raise HTTPException(
            status_code=429,
            detail="This voice assistant is busy right now. Please try again shortly.",
            headers={"Retry-After": str(decision.retry_after)},
        )

    # The hourly count bounds how many keys are minted; this bounds how many
    # sessions run at once. One lease per key, named by the embed session id so
    # the widget can end it (`POST /{id}/end`); it lapses by itself after the
    # longest a session is allowed to run (plus the key's own start window),
    # because nothing at OpenAI ends a WebRTC session for us.
    embed_session = mint_embed_session(agent_id=str(agent.id), site=site)
    try:
        lease = await _take_token_lease(agent, request, embed_session, decision, log)
    except asyncio.CancelledError:
        # The hourly count is already taken; a cancelled acquire must refund it.
        await asyncio.shield(release_embed_key(decision))
        raise

    log.info("requesting_ephemeral_token", model=realtime_model)

    # Request ephemeral key from OpenAI (GA endpoint: /v1/realtime/client_secrets)
    try:
        response = await post_client_secret(
            api_key,
            session_config,
            expires_after_seconds=settings.EMBED_KEY_TTL_SECONDS,
        )
    except asyncio.CancelledError:
        await asyncio.shield(_give_back(decision, lease))
        raise
    except httpx.RequestError as e:
        await _give_back(decision, lease)
        # The type only: the text of a transport error names the host and can
        # carry request details.
        log.error("openai_token_request_error", error_type=type(e).__name__)  # noqa: TRY400 - no traceback: it carries the text
        raise provider_unreachable(e) from e

    if not response.is_success:
        await _give_back(decision, lease)
        log.error(
            "openai_token_error",
            status_code=response.status_code,
            response_length=len(response.text),
            provider_message=provider_error_message(response),
        )
        # The provider's own words stay in the log. Its error can quote the
        # request back, and the request now carries the agent's instructions.
        raise HTTPException(status_code=502, detail="The voice provider refused to start a session")

    try:
        key = parse_client_secret(response)
    except ClientSecretError as e:
        await _give_back(decision, lease)
        log.exception("openai_token_unusable", error=str(e))
        raise HTTPException(
            status_code=502, detail="The voice provider returned no session key"
        ) from e
    log.info("ephemeral_token_created")

    return {
        "value": key["value"],
        "expires_at": key["expires_at"],
        # What the page shows and says first. Not the instructions: those went
        # to the model provider with the session above.
        "agent": {
            "name": agent.name,
            "voice": agent_voice,
            "language": agent.language,
            "initial_greeting": agent.initial_greeting,
        },
        "model": realtime_model,
        # Names and argument shapes only, so the page can route a tool call to
        # /tool-call. Empty unless the owner allowed tools for embedded sessions.
        "tools": tools,
        # Every later call from this widget (/tool-call, /transcript)
        # must send this back in the X-Embed-Session header.
        "session_token": embed_session.token,
        "session_expires_in": embed_session.expires_in,
    }


class ToolCallRequest(BaseModel):
    """Request model for tool execution."""

    tool_name: str = Field(max_length=SHORT_TEXT_MAX_CHARS)
    arguments: BoundedDict


class SaveTranscriptRequest(BaseModel):
    """Request model for saving call transcript."""

    session_id: str = Field(max_length=SHORT_TEXT_MAX_CHARS)
    # Not capped here: a transcript over the limit is stored cut, with the marker,
    # rather than refused and lost. The body cap bounds the request.
    transcript: str
    duration_seconds: int = Field(default=0, ge=0, le=MAX_DURATION_SECONDS)


@router.post("/{public_id}/tool-call", dependencies=[Depends(require_rate_limit_store)])
@limiter.limit("120/minute")
@limiter.limit("30/minute", key_func=_session_key)
async def execute_embed_tool_call(
    public_id: str,
    tool_request: ToolCallRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
    x_embed_session: str | None = Header(None),
) -> dict[str, Any]:
    """Execute a tool call for an embed widget.

    This endpoint allows the frontend to proxy tool calls from OpenAI
    Realtime API to the backend for execution with proper credentials.

    Security:
    - Origin validation against allowed domains
    - Only tools enabled for the agent are executed
    """

    log = logger.bind(
        endpoint="embed_tool_call",
        public_id=public_id,
        tool_name=tool_request.tool_name,
        origin=origin,
    )

    # Get agent
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        log.warning("agent_not_found")
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.embed_enabled or not agent.is_active:
        log.warning("agent_not_available")
        raise HTTPException(status_code=403, detail="Agent not available")

    _require_session(x_embed_session, origin, x_embed_parent_origin, agent, log)

    if not tools_allowed(agent.embed_settings):
        log.warning("embed_tools_not_allowed")
        raise HTTPException(
            status_code=403, detail="Tools are not enabled for embedded sessions of this agent"
        )

    # agent.user_id is now directly the integer user ID
    user_id_int = agent.user_id

    # Get workspace for this agent (needed for proper CRM scoping)
    workspace_id = await agent_workspace_id(db, agent)

    # Get integration credentials for the workspace
    integrations: dict[str, dict[str, Any]] = {}
    if workspace_id:
        integrations = await get_workspace_integrations(
            user_id_to_uuid(agent.user_id), workspace_id, db
        )

    # Create tool registry with workspace context
    from app.services.tools.registry import ToolRegistry

    tool_registry = ToolRegistry(
        db=db,
        user_id=user_id_int,
        integrations=integrations,
        workspace_id=workspace_id,
    )

    # Get the enabled tools for this agent (same method as token endpoint)
    enabled_tool_defs = tool_registry.get_all_tool_definitions(
        agent.enabled_tools or [], agent.enabled_tool_ids
    )
    enabled_tool_names = {
        t.get("name") or t.get("function", {}).get("name") for t in enabled_tool_defs
    }

    # Validate the requested tool is in the enabled tools list
    if tool_request.tool_name not in enabled_tool_names:
        log.warning(
            "tool_not_enabled",
            requested=tool_request.tool_name,
            enabled=list(enabled_tool_names),
        )
        return {
            "success": False,
            "error": f"Tool '{tool_request.tool_name}' is not enabled for this agent",
        }

    try:
        result = await tool_registry.execute_tool(
            tool_request.tool_name,
            tool_request.arguments,
        )
        log.info("tool_executed", success=result.get("success"))
        return result
    except Exception as e:
        log_exception(log, "tool_execution_error", e)
        return tool_failure(e, "tool")
    finally:
        await tool_registry.close()


@router.post("/{public_id}/transcript")
@limiter.limit("20/minute")
@limiter.limit("3/minute", key_func=_session_key)
async def save_embed_transcript(
    public_id: str,
    transcript_request: SaveTranscriptRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    origin: str | None = Header(None),
    x_embed_parent_origin: str | None = Header(None),
    x_embed_session: str | None = Header(None),
) -> dict[str, Any]:
    """Save a call transcript from an embed widget session.

    This endpoint creates a CallRecord with the transcript for widget calls.
    Widget calls use 'widget' as the provider since they're not telephony calls.

    Security:
    - Origin validation against allowed domains
    - Only saves for active, embed-enabled agents
    """
    from app.models.call_record import CallDirection, CallRecord, CallStatus

    log = logger.bind(
        endpoint="embed_transcript",
        public_id=public_id,
        session_id=transcript_request.session_id,
        origin=origin,
    )

    # Get agent
    agent = await get_agent_by_public_id(public_id, db)
    if not agent:
        log.warning("agent_not_found")
        raise HTTPException(status_code=404, detail="Agent not found")

    if not agent.embed_enabled or not agent.is_active:
        log.warning("agent_not_available")
        raise HTTPException(status_code=403, detail="Agent not available")

    embed_session = _require_session(x_embed_session, origin, x_embed_parent_origin, agent, log)

    # Check if transcripts are enabled for this agent
    if not agent.enable_transcript:
        log.info("transcripts_disabled_for_agent")
        return {"success": True, "message": "Transcripts not enabled for this agent"}

    # Skip if transcript is empty
    if not transcript_request.transcript.strip():
        log.info("empty_transcript_skipped")
        return {"success": True, "message": "Empty transcript skipped"}

    # Get workspace for this agent
    workspace_id = await agent_workspace_id(db, agent)

    # Create call record for widget session
    call_record = CallRecord(
        # call_records keys its owner by UUID while Agent carries the integer
        # user id; the integer raises on insert against Postgres.
        user_id=user_id_to_uuid(agent.user_id),
        workspace_id=workspace_id,
        provider="widget",
        # The session the server minted, not an identifier the browser chose.
        provider_call_id=f"embed-{embed_session.session_id}",
        agent_id=agent.id,
        direction=CallDirection.INBOUND.value,
        status=CallStatus.COMPLETED.value,
        from_number="widget",
        to_number="widget",
        duration_seconds=transcript_request.duration_seconds,
        transcript=truncate_with_marker(transcript_request.transcript, TRANSCRIPT_MAX_CHARS),
        started_at=datetime.now(UTC) - timedelta(seconds=transcript_request.duration_seconds),
        ended_at=datetime.now(UTC),
    )
    db.add(call_record)
    await db.commit()

    log.info(
        "transcript_saved",
        record_id=str(call_record.id),
        transcript_length=len(transcript_request.transcript),
        duration_seconds=transcript_request.duration_seconds,
    )

    return {"success": True, "call_id": str(call_record.id)}
