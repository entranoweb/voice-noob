"""Rate limiter configuration.

Counts live in Redis, so a limit is one limit for the deployment and not one per
worker process. They used to live in each process's memory: with four workers a
"10/minute" endpoint served forty a minute, more with more workers, and the
number written next to each route described nothing that was enforced.

When Redis cannot be reached the limiter does not stop limiting and does not
start refusing everything. It falls back to counting in this process's memory,
with the same limits, and goes back to Redis when Redis answers again (it
re-checks on a backoff of 1 to 8 seconds). During an outage a limit is therefore
per worker again: looser than configured by a factor of the worker count, never
absent. That is a deliberate difference from the single-use stream tokens
(``app.core.stream_token_use``), which refuse outright without Redis: there the
loss is one phone call, here it would be every request to the API, the login
page included. The fallback is logged once per outage by the ``slowapi`` logger
("Rate limit storage unreachable").

Login, registration and every route that spends money or reaches a person
(model sessions and tokens, SMS and tool calls, carrier purchases, outbound
calls, test and QA runs, the public embed's session/token/tool-call/transcript)
are the exception, outside DEBUG: they depend on ``require_rate_limit_store`` and
are refused with 503 while the store is unreachable. Routes that only read or
edit the caller's own records keep the per-worker fallback. The per-route table
is in ``tests/unit/test_redis_down_fail_closed.py``.

A per-worker count is no bound on password guesses (four workers, four times the
guesses, and a restart zeroes it) and no bound on spend. Redis being down already
takes the media path down (``app.core.stream_token_use``), so refusing these
actions for the length of an outage costs little more than the outage already does.

``RATE_LIMIT_STORAGE_URI`` overrides where counts are kept. ``memory://`` is the
old per-process behaviour, for a single-process deployment with no Redis and for
the test suite.
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import TYPE_CHECKING, Any

import jwt
import structlog
from fastapi import HTTPException, Request
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address

from app.core.config import settings
from app.monitoring.metrics import record_redis_refusal

if TYPE_CHECKING:
    from slowapi.errors import RateLimitExceeded
    from starlette.responses import Response

logger = structlog.get_logger()

MEMORY_STORAGE_URI = "memory://"
KEY_PREFIX = "ratelimit"

# The limiter's Redis client is synchronous and is called on the event loop, so
# an unreachable Redis must fail in a fraction of a second rather than hold
# every request for the default socket timeout.
_REDIS_TIMEOUT_SECONDS = 0.25


def user_or_ip_key(request: Request) -> str:
    """Rate-limit key: the signed-in user when the bearer token verifies, else the address.

    Used for routes that spend the account's own provider key, where one user
    behind a shared address (an office, a proxy) must not use up everyone's
    allowance and one user must not get a fresh allowance per address. The token
    is checked with the same secret and algorithm as authentication, so a forged
    or expired ``sub`` cannot choose its own bucket: it lands in the address
    bucket. The route's own dependency still rejects it with 401 before the
    limit is counted.
    """
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.lower() == "bearer" and token:
        try:
            payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.ALGORITHM])
        except jwt.PyJWTError:
            payload = {}
        sub = payload.get("sub")
        if sub is not None:
            return f"user:{sub}"
    return get_remote_address(request)


def rate_limit_storage_uri() -> str:
    """Where rate-limit counts are kept: the override if set, else Redis."""
    configured = (settings.RATE_LIMIT_STORAGE_URI or "").strip()
    if configured:
        return configured
    return str(settings.REDIS_URL)


def build_limiter(storage_uri: str | None = None) -> Limiter:
    """A limiter that counts in ``storage_uri`` (default: the configured store).

    Every worker process builds one of these from the same settings, which is
    what makes them share counts.
    """
    uri = storage_uri or rate_limit_storage_uri()
    options: dict[str, Any] = {}
    if not uri.startswith(MEMORY_STORAGE_URI):
        options = {
            "socket_connect_timeout": _REDIS_TIMEOUT_SECONDS,
            "socket_timeout": _REDIS_TIMEOUT_SECONDS,
        }
    return Limiter(
        key_func=get_remote_address,
        storage_uri=uri,
        storage_options=options,
        key_prefix=KEY_PREFIX,
        # Same limits, counted in this process, while the store is unreachable.
        in_memory_fallback_enabled=True,
    )


limiter = build_limiter()


def _retry_after_seconds(request: Request) -> int:
    """Whole seconds until the limit that just refused ``request`` frees a slot.

    Asks the store when the window resets. If the store cannot say (it went
    away between the refusal and now), the full window is the safe answer:
    never earlier than the truth.
    """
    hit = getattr(request.state, "view_rate_limit", None)
    if hit is None:
        return 1
    item, key_parts = hit
    try:
        reset_at, _remaining = limiter.limiter.get_window_stats(item, *key_parts)
        seconds = math.ceil(reset_at - time.time())
    except Exception:
        seconds = int(item.get_expiry())
    return max(1, seconds)


def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> Response:
    """slowapi's 429, plus ``Retry-After`` so a client knows when to try again.

    slowapi adds the header only with ``headers_enabled``, and that switch makes
    every limited route declare a ``response`` parameter or fail. One header on
    the refusal is all that is wanted, so it is added here.
    """
    response = _rate_limit_exceeded_handler(request, exc)
    response.headers["Retry-After"] = str(_retry_after_seconds(request))
    return response


def _store_reachable(lim: Limiter) -> bool:
    """Whether ``lim``'s storage answers. Memory storage always does. Never raises."""
    try:
        return bool(lim._storage.check())  # noqa: SLF001 (slowapi exposes no public probe)
    except Exception:
        return False


async def require_rate_limit_store(request: Request) -> None:
    """Route dependency: refuse with 503 when the limit cannot be counted in Redis.

    For routes where a per-worker fallback count is not a real limit (login,
    registration, anything that spends money or messages a person). A no-op in DEBUG. The probe is the sync storage client with a
    quarter-second timeout, so it runs off the event loop.
    """
    if not settings.rate_limit_fails_closed:
        return
    if await asyncio.to_thread(_store_reachable, limiter):
        return
    record_redis_refusal("rate_limit")
    logger.error(
        "rate_limit_store_unavailable",
        path=request.url.path,
        detail="Rate-limit storage is unreachable; refusing instead of counting per worker.",
    )
    sign_in = request.url.path.startswith("/api/v1/auth/")
    raise HTTPException(
        status_code=503,
        detail=(
            "Sign-in is temporarily unavailable. Try again shortly."
            if sign_in
            else "This action is temporarily unavailable. Try again shortly."
        ),
        headers={"Retry-After": "15"},
    )


# Limit strings for the /testing routes that spend the workspace's model key.
# Read from settings on each request, through this module's own reference, so a
# changed setting applies without a restart of the decorator and a test that
# patches another module's ``settings`` does not break the limit string.
def testing_run_limit() -> str:
    return f"{settings.TESTING_RUN_RATE_LIMIT_PER_MINUTE}/minute"


def testing_check_limit() -> str:
    return f"{settings.TESTING_CHECK_RATE_LIMIT_PER_MINUTE}/minute"


def testing_run_all_limit() -> str:
    return f"{settings.TESTING_RUN_ALL_RATE_LIMIT_PER_MINUTE}/minute"
