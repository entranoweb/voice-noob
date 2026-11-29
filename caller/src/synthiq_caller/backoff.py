"""Retrying a provider's rate limit or outage without hammering it or doubling a side effect.

On 429 and 5xx the provider's own ``Retry-After`` (delay-seconds or an HTTP-date) is honoured;
without one the delay doubles from ``base_s`` up to ``cap_s`` with jitter. Attempts and the total
time spent are both bounded, and a ``Retry-After`` that would pass the time bound is not waited
for: the last response is returned and the caller fails loudly. Any other 4xx is never retried.

References: https://www.twilio.com/docs/api/errors/20429 (Twilio 429: back off and retry),
https://www.rfc-editor.org/rfc/rfc9110#field.retry-after (the header's two forms).
"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

import httpx

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 5
    base_s: float = 1.0
    cap_s: float = 30.0
    # Everything spent waiting, from the first attempt: past it the caller gets the failure.
    total_s: float = 90.0


def retryable_status(status: int) -> bool:
    return status == 429 or 500 <= status < 600


def retry_after_s(headers: Mapping[str, str], *, now: datetime | None = None) -> float | None:
    """The ``Retry-After`` delay in seconds, or None when absent or not understood."""
    value = next((v for k, v in headers.items() if k.lower() == "retry-after"), "").strip()
    if not value:
        return None
    if value.isascii() and value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


def next_delay(
    policy: RetryPolicy,
    attempt: int,
    spent_s: float,
    headers: Mapping[str, str] | None,
    jitter: Callable[[], float],
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> float | None:
    """How long to wait before attempt ``attempt + 1``; None means give up."""
    if attempt >= policy.max_attempts:
        return None
    delay = retry_after_s(headers, now=now()) if headers is not None else None
    if delay is None:
        ceiling = min(policy.cap_s, policy.base_s * 2 ** (attempt - 1))
        delay = ceiling * (0.5 + 0.5 * jitter())
    if spent_s + delay > policy.total_s:
        return None
    return delay


async def send_with_backoff(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen
    sleep: Sleep = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    jitter: Callable[[], float] = random.random,
    retry_transport: Callable[[httpx.TransportError], bool] = lambda _: True,
    retry_status: Callable[[int], bool] = retryable_status,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> httpx.Response:
    """Send until a non-retryable answer or the bounds run out; returns the last response.

    A transport error is retried only when ``retry_transport`` says the request cannot have
    been acted on; otherwise (or when out of bounds) it is raised.
    """
    began = clock()
    attempt = 0
    while True:
        attempt += 1
        try:
            response = await send()
        except httpx.TransportError as error:
            delay = (
                next_delay(policy, attempt, clock() - began, None, jitter)
                if retry_transport(error)
                else None
            )
            if delay is None:
                raise
            await sleep(delay)
            continue
        if not retry_status(response.status_code):
            return response
        delay = next_delay(policy, attempt, clock() - began, response.headers, jitter, now)
        if delay is None:
            return response
        await sleep(delay)
