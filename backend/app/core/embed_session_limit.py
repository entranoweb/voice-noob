"""A ceiling on embed sockets open at once, per agent and per visitor.

``POST /embed/{id}/session`` is public and only rate-limited per minute, and each
socket it leads to can run ``EMBED_SESSION_MAX_SECONDS`` on the agent owner's model
key. Without a cap on how many are open together, one address held about 150
15-minute conversations. A slot is held from the moment the socket is admitted
until it ends, however it ends.

Each scope is a Redis sorted set of slot ids scored by the time the slot lapses.
A slot is released explicitly when the socket ends; the score is the backstop for
a worker that died before it could (a crash, a SIGKILL), so a leaked slot frees
itself no later than the session's own maximum length. Admission drops lapsed
slots, adds its own, and counts, in one MULTI; a socket that finds the set over its
cap takes its own slot back out, so two sockets cannot both take the last slot (at
worst, both are refused).

It fails closed, like ``app.core.embed_key_limit``: when Redis cannot be reached
the socket is refused, because a Redis outage must not remove the only cap on
spend. The visitor is hashed before it goes into a key or a log line.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from dataclasses import dataclass
from typing import Any

import structlog

import app.db.redis as redis_module
from app.core.config import settings
from app.monitoring.metrics import record_redis_refusal

logger = structlog.get_logger()

_KEY_PREFIX = "embed-session-slots:"


@dataclass(frozen=True)
class SessionSlot:
    allowed: bool
    store_unavailable: bool = False
    scope: str = ""  # "ip" or "agent": which cap was reached
    client_hash: str = ""
    limit: int = 0
    keys: tuple[str, ...] = ()
    slot_id: str = ""
    lease_key: str = ""
    retry_after: int = 0


async def _store() -> Any:
    """The Redis client slots are kept in. One seam, so tests can replace it."""
    return await redis_module.get_redis()


async def _discard(keys: tuple[str, ...], lease_key: str, slot_id: str) -> None:
    """Take ``slot_id`` out of ``keys`` and drop its lease record. Never raises."""
    try:
        redis = await _store()
        for key in keys:
            await redis.zrem(key, slot_id)
        await redis.delete(lease_key)
    except Exception as exc:
        logger.warning("embed_session_slot_release_failed", error=type(exc).__name__)


async def acquire_session_slot(
    agent_id: str, client_ip: str, *, lapse_in: float, slot_id: str | None = None
) -> SessionSlot:
    """Take a slot for one widget session of ``agent_id`` from ``client_ip``.

    ``lapse_in`` is how many seconds the slot may be held at most. ``slot_id``
    lets a caller name the slot (the ``/token`` route uses the embed session id,
    so the widget can hand it back to end the lease). If the task is cancelled
    after the slot may have been written, the slot is taken back out before the
    cancellation propagates, so no slot is left without an owner.
    """
    ip_limit = int(settings.EMBED_SESSIONS_PER_IP_PER_AGENT)
    agent_limit = int(settings.EMBED_SESSIONS_PER_AGENT)
    ip_hash = hashlib.sha256(client_ip.encode("utf-8")).hexdigest()[:32]
    keys = (f"{_KEY_PREFIX}ip:{agent_id}:{ip_hash}", f"{_KEY_PREFIX}agent:{agent_id}")
    slot_id = slot_id or uuid.uuid4().hex
    lease_key = f"{_KEY_PREFIX}lease:{slot_id}"
    now = time.time()
    try:
        redis = await _store()
        async with redis.pipeline(transaction=True) as pipe:
            for key in keys:
                pipe.zremrangebyscore(key, "-inf", now)
                pipe.zadd(key, {slot_id: now + max(1.0, lapse_in) + 5})
                pipe.zcard(key)
                pipe.expire(key, int(settings.EMBED_SESSION_MAX_SECONDS) + 65)
            pipe.set(lease_key, ip_hash, ex=int(settings.EMBED_SESSION_MAX_SECONDS) + 3600)
            results = await pipe.execute()
        ip_count, agent_count = int(results[2]), int(results[6])
        full = ("ip", ip_limit) if ip_count > ip_limit else None
        if full is None and agent_count > agent_limit:
            full = ("agent", agent_limit)
        if full is not None:
            # Not inside the MULTI above: whether this socket is over the cap is
            # only known once the count is back. Between the two a racing socket
            # may see this entry and be refused too; it is never admitted wrongly.
            retry_after = 0
            full_key = keys[0] if full[0] == "ip" else keys[1]
            await _discard(keys, lease_key, slot_id)
            oldest = await redis.zrange(full_key, 0, 0, withscores=True)
            if oldest:
                retry_after = max(1, int(oldest[0][1] - now) + 1)
            return SessionSlot(
                False,
                scope=full[0],
                limit=full[1],
                client_hash=ip_hash[:12],
                retry_after=retry_after or 30,
            )
    except asyncio.CancelledError:
        await asyncio.shield(_discard(keys, lease_key, slot_id))
        raise
    except Exception as exc:
        logger.error(  # noqa: TRY400
            "embed_session_slot_store_unavailable",
            error=type(exc).__name__,
            detail="Redis could not count this socket, so it is refused: failing closed.",
        )
        record_redis_refusal("embed_session")
        return SessionSlot(False, store_unavailable=True)
    return SessionSlot(True, keys=keys, slot_id=slot_id, lease_key=lease_key)


async def release_session_slot(slot: SessionSlot) -> None:
    """Give a slot back. Safe to call for a slot that was never taken."""
    if not slot.allowed or not slot.keys:
        return
    # The score frees it by itself when the session's maximum length passes.
    await _discard(slot.keys, slot.lease_key, slot.slot_id)


async def release_session_slot_by_id(agent_id: str, slot_id: str) -> bool:
    """End the lease ``slot_id`` for ``agent_id``. True if a lease was found.

    The visitor's address is read back from the lease record, so this works
    when the request that ends it comes from a different address.
    """
    lease_key = f"{_KEY_PREFIX}lease:{slot_id}"
    try:
        redis = await _store()
        ip_hash = await redis.get(lease_key)
    except Exception as exc:
        logger.warning("embed_session_slot_release_failed", error=type(exc).__name__)
        return False
    if not ip_hash:
        return False
    keys = (f"{_KEY_PREFIX}ip:{agent_id}:{ip_hash}", f"{_KEY_PREFIX}agent:{agent_id}")
    await _discard(keys, lease_key, slot_id)
    return True


__all__ = [
    "SessionSlot",
    "acquire_session_slot",
    "release_session_slot",
    "release_session_slot_by_id",
]
