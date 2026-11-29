"""A single-use ticket that lets a browser open the dashboard realtime socket.

A browser cannot set an ``Authorization`` header on a WebSocket, so the socket
used to take the user's access token as ``?token=``. That token grants the whole
account for as long as it lives, and a query string is written to access logs,
proxy logs and error reports. This replaces it: the signed-in client POSTs to
``/api/v1/realtime/ticket`` with its normal header, gets an opaque ticket good
for ``TICKET_TTL_SECONDS`` and one use, and presents that as ``?ticket=``. What
leaks from a URL is then a string that has already been spent, or expired.

The ticket is random, not signed: it means nothing without the Redis entry. Only
its SHA-256 is stored, so a key listing hands out nothing usable. Redemption is
``GETDEL``, so two sockets presenting one ticket cannot both win. It fails
closed: with Redis unreachable no ticket can be minted or redeemed.
"""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

import structlog

import app.db.redis as redis_module

logger = structlog.get_logger()

TICKET_TTL_SECONDS = 30
_KEY_PREFIX = "ws-ticket:"
_PREFIX = "wst_"


class TicketStoreUnavailableError(RuntimeError):
    """Redis could not be reached, so no ticket can be minted."""


async def _store() -> Any:
    """The Redis client tickets live in. One seam, so tests can replace it."""
    return await redis_module.get_redis()


def _key(ticket: str) -> str:
    return _KEY_PREFIX + hashlib.sha256(ticket.encode("utf-8")).hexdigest()


async def mint_ws_ticket(user_id: int, agent_id: str) -> str:
    """A fresh ticket for ``user_id`` to open the socket of ``agent_id``. Raises ``TicketStoreUnavailableError``."""
    ticket = _PREFIX + secrets.token_urlsafe(32)
    try:
        redis = await _store()
        await redis.set(_key(ticket), f"{user_id}:{agent_id}", ex=TICKET_TTL_SECONDS)
    except Exception as exc:
        logger.error("ws_ticket_mint_store_unavailable", error=type(exc).__name__)  # noqa: TRY400
        raise TicketStoreUnavailableError from exc
    return ticket


async def redeem_ws_ticket(ticket: str | None, agent_id: str) -> int | None:
    """The user id a ticket was minted for, consuming it; None if unknown, spent,
    expired, minted for a different agent, or the store is down. A ticket
    presented for the wrong agent is spent all the same."""
    if not ticket or not ticket.startswith(_PREFIX):
        return None
    try:
        redis = await _store()
        value = await redis.getdel(_key(ticket))
    except Exception as exc:
        logger.error("ws_ticket_redeem_store_unavailable", error=type(exc).__name__)  # noqa: TRY400
        return None
    if value is None:
        return None
    user_part, _, agent_part = str(value).partition(":")
    if agent_part != agent_id:
        return None
    try:
        return int(user_part)
    except ValueError:
        return None
