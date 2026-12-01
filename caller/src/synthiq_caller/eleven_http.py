"""One way to make an ElevenLabs request: back off, and say plainly when it gave up.

Every ElevenLabs request the rig makes goes through ``eleven_request``: a 429 waits the
``Retry-After``, a 5xx or a connection error backs off with jitter, both bounded (see
``backoff``); any other 4xx is final at once. When the request does not succeed the error names
the request and how many attempts were made. It is an ``httpx`` error, so a caller that already
treats one as "the rig could not do this" (a connect that never placed the call, a trace that
could not be read) keeps doing so: nothing here turns a failed request into an empty answer.
"""

from __future__ import annotations

import asyncio
import random
from collections.abc import Awaitable, Callable, Collection

import httpx

from synthiq_caller.backoff import RetryPolicy, Sleep, send_with_backoff


class ElevenLabsRequestFailed(httpx.HTTPStatusError):
    """The platform answered with an error, after ``attempts`` attempts."""

    def __init__(self, what: str, attempts: int, response: httpx.Response) -> None:
        super().__init__(
            f"ElevenLabs request failed: {what}: HTTP {response.status_code} "
            f"after {_attempts(attempts)}",
            request=response.request,
            response=response,
        )
        self.what = what
        self.attempts = attempts


class ElevenLabsUnreachable(httpx.TransportError):
    """The platform could not be reached (timeout, refused), after ``attempts`` attempts."""

    def __init__(self, what: str, attempts: int, cause: httpx.TransportError) -> None:
        super().__init__(
            f"ElevenLabs request failed: {what}: {type(cause).__name__} after {_attempts(attempts)}"
        )
        self.what = what
        self.attempts = attempts


def _attempts(count: int) -> str:
    return f"{count} attempt" + ("" if count == 1 else "s")


async def eleven_request(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    what: str,
    accept: Collection[int] = (),
    policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen
    sleep: Sleep | None = None,
    jitter: Callable[[], float] = random.random,
) -> httpx.Response:
    """The response, or an error naming ``what`` and the attempts made.

    A status below 400, or one listed in ``accept`` (a caller that polls treats 404 as "not
    yet"), is returned. ``sleep`` is looked up at call time so a rig-wide pause can be replaced.
    """
    attempts = 0

    async def counted() -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return await send()

    try:
        response = await send_with_backoff(
            counted, policy=policy, sleep=sleep or asyncio.sleep, jitter=jitter
        )
    except httpx.TransportError as error:
        raise ElevenLabsUnreachable(what, attempts, error) from error
    if response.status_code >= 400 and response.status_code not in accept:
        raise ElevenLabsRequestFailed(what, attempts, response)
    return response
