"""Finding a phone call's trace when the carrier's call id is all the caller has.

Over a socket the engine hands the caller its own conversation id. Over a
telephone line it does not: the caller dials a number, and the id it holds is
the carrier's, for its own outbound leg. The agent's platform files the same
call under a different id, for the inbound leg it answered.

So the trace has to be looked for. A ``ConversationFinder`` does that for one
platform; ``LookupTraceReader`` puts a finder in front of that platform's
ordinary trace reader, so the rest of the caller reads a phone call's trace
exactly as it reads any other.

The rule that matters: a lookup that does not find exactly one call fails. It
never picks the nearest, the newest or the first. A call graded against another
call's trace would be worse than a call not graded at all.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Protocol

import httpx

from synthiq_caller.backoff import RetryPolicy, Sleep
from synthiq_caller.eleven_http import eleven_request
from synthiq_caller.numbers import same_number
from synthiq_caller.regions import GLOBAL_API
from synthiq_caller.traces.base import Trace, TraceReader

ELEVENLABS_API = GLOBAL_API


class TraceNotFound(RuntimeError):
    """No single call on the agent's platform could be matched to the phone call."""


class TraceAmbiguous(TraceNotFound):
    """Two or more calls matched. Waiting will not remove one, so a lookup stops at once."""


# The platform files a conversation when the inbound leg arrives, between our dial and the
# hang-up. A call's own dial and end times, widened by a small clock skew, bound where its
# conversation can be; a previous call's conversation started before this call was dialled.
DEFAULT_SKEW_S = 15.0
# When the end of the call was not recorded, how long after the dial to keep looking.
OPEN_ENDED_CALL_S = 120.0


@dataclass(frozen=True)
class PhoneCall:
    """What the caller knows about a call it placed."""

    carrier_ref: str
    to_number: str
    from_number: str
    dialled_at_unix: float
    ended_at_unix: float = 0.0
    # Conversations that belong to other calls, for a lookup made after the fact.
    exclude: frozenset[str] = frozenset()

    @staticmethod
    def from_log(carrier_ref: str, log: dict[str, Any]) -> PhoneCall | None:
        """From a stored run's ``phone`` block; None when it cannot place the call in time."""
        dialled = float(log.get("dialled_at_unix") or 0.0)
        if not dialled or not log.get("to_number"):
            return None
        return PhoneCall(
            carrier_ref=carrier_ref,
            to_number=str(log.get("to_number") or ""),
            from_number=str(log.get("from_number") or ""),
            dialled_at_unix=dialled,
            ended_at_unix=float(log.get("ended_at_unix") or 0.0),
        )


class ConversationFinder(Protocol):
    async def find(self, call: PhoneCall) -> str:
        """The platform's own id for ``call``. Raises ``TraceNotFound``."""
        ...


class ElevenLabsNumberTimeFinder:
    """Match on the number that was dialled, the number it was dialled from, and the time.

    ``GET /v1/convai/conversations`` lists conversations whose start time is
    inside ``[dialled - skew, ended + skew]``: this call's own span, so the call
    before it on the same pair of numbers is not in it. Conversations an
    earlier call of this finder already took (``claim``) are left out too. Each
    candidate's ``metadata.phone_call`` then says
    which of the agent's numbers took it (``agent_number``), who rang
    (``external_number``) and which way it went (``direction``). Exactly one
    inbound conversation must match.
    """

    def __init__(
        self,
        api_key: str,
        *,
        agent_id: str = "",
        window_s: float = DEFAULT_SKEW_S,
        match_caller_number: bool = True,
        api: str = ELEVENLABS_API,
        client: httpx.AsyncClient | None = None,
        claimed: Iterable[str] = (),
        policy: RetryPolicy = RetryPolicy(),  # noqa: B008 - frozen
        sleep: Sleep = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
    ) -> None:
        self._policy = policy
        self._sleep = sleep
        self._jitter = jitter
        self._key = api_key
        self._agent_id = agent_id
        self._window_s = window_s
        self._match_caller = match_caller_number
        self._api = api
        self._client = client
        self._claimed: set[str] = {c for c in claimed if c}

    def claim(self, conversation_ids: Iterable[str]) -> None:
        """Conversations that belong to calls already placed; none can be this call's."""
        self._claimed.update(c for c in conversation_ids if c)

    async def _get(self, client: httpx.AsyncClient, path: str, **params: Any) -> dict[str, Any]:
        # 429 and 5xx: Retry-After, else backoff, bounded. A give-up raises the status error,
        # which is not TraceNotFound: the lookup could not run, it did not find nothing.
        what = "list conversations" if path.endswith("/conversations") else f"read {path}"
        response = await eleven_request(
            lambda: client.get(
                f"{self._api}{path}", params=params or None, headers={"xi-api-key": self._key}
            ),
            what=f"look up the call: {what}",
            policy=self._policy,
            sleep=self._sleep,
            jitter=self._jitter,
        )
        body: dict[str, Any] = response.json()
        return body

    async def _candidates(self, client: httpx.AsyncClient, call: PhoneCall) -> list[str]:
        params: dict[str, Any] = {
            "call_start_after_unix": int(call.dialled_at_unix - self._window_s),
            "call_start_before_unix": int(
                (call.ended_at_unix or call.dialled_at_unix + OPEN_ENDED_CALL_S) + self._window_s
            ),
            "page_size": 100,
        }
        if self._agent_id:
            params["agent_id"] = self._agent_id
        found: list[str] = []
        for _ in range(5):  # five pages of a hundred is far more than one window holds
            page = await self._get(client, "/convai/conversations", **params)
            found.extend(str(c.get("conversation_id") or "") for c in page.get("conversations", []))
            if not page.get("has_more") or not page.get("next_cursor"):
                break
            params["cursor"] = page["next_cursor"]
        return [c for c in found if c and c not in self._claimed and c not in call.exclude]

    def _matches(self, conversation: dict[str, Any], call: PhoneCall) -> bool:
        phone = (conversation.get("metadata") or {}).get("phone_call") or {}
        if not phone or str(phone.get("direction") or "inbound") != "inbound":
            return False
        if not same_number(str(phone.get("agent_number") or ""), call.to_number):
            return False
        if not self._match_caller:
            return True
        return same_number(str(phone.get("external_number") or ""), call.from_number)

    async def find(self, call: PhoneCall) -> str:
        client = self._client or httpx.AsyncClient(timeout=30)
        try:
            candidates = await self._candidates(client, call)
            matched = [
                candidate
                for candidate in candidates
                if self._matches(
                    await self._get(client, f"/convai/conversations/{candidate}"), call
                )
            ]
        finally:
            if self._client is None:
                await client.aclose()
        whose = f"to {call.to_number}" + (f" from {call.from_number}" if self._match_caller else "")
        if not matched:
            raise TraceNotFound(
                f"trace not found: no inbound conversation {whose} started within "
                f"{self._window_s:.0f}s of the call ({len(candidates)} conversation(s) in the "
                "window)"
            )
        if len(matched) > 1:
            raise TraceAmbiguous(
                f"trace not found: {len(matched)} conversations {whose} started within "
                f"{self._window_s:.0f}s of the call; refusing to guess which is this one"
            )
        self._claimed.add(matched[0])
        return matched[0]


class LookupTraceReader:
    """A trace reader for calls known only by the carrier's id."""

    def __init__(
        self,
        finder: ConversationFinder,
        inner: TraceReader,
        call_for: Callable[[str], PhoneCall | None],
        *,
        find_wait_s: float = 45.0,
        retry_s: float = 2.0,
        max_retry_s: float = 10.0,
        wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._finder = finder
        self._inner = inner
        self._call_for = call_for
        self._find_wait_s = find_wait_s
        self._retry_s = retry_s
        self._max_retry_s = max_retry_s
        self._wait = wait
        self._clock = clock
        self._found: dict[str, str] = {}

    async def _find(self, call: PhoneCall) -> str:
        """Look until found or out of time: platforms list a call a moment after it ends.

        The time allowed counts the lookups as well as the pauses between them, and the
        pauses grow, so a slow platform is asked a handful of times, not hundreds.
        Two matches end the lookup at once: waiting does not remove one.
        """
        spent = 0.0
        delay = self._retry_s
        while True:
            began = self._clock()
            try:
                return await self._finder.find(call)
            except TraceAmbiguous:
                raise
            except TraceNotFound:
                spent += max(0.0, self._clock() - began)
                if spent >= self._find_wait_s:
                    raise
            pause = min(delay, self._max_retry_s, self._find_wait_s - spent)
            await self._wait(pause)
            spent += pause
            delay *= 2

    async def read(self, call_ref: str) -> Trace:
        if call_ref not in self._found:
            call = self._call_for(call_ref)
            if call is None:
                raise TraceNotFound(
                    f"trace not found: nothing is known about phone call {call_ref} "
                    "(no number or time to look it up by)"
                )
            self._found[call_ref] = await self._find(call)
        return await self._inner.read(self._found[call_ref])


def calls_in(directory: Path) -> Callable[[str], PhoneCall | None]:
    """The phone calls a directory of stored runs holds, by carrier id.

    A call is looked for again after the fact with the conversations of the directory's
    other runs set aside, so it cannot be matched to another call's. Its own stored
    conversation is not set aside: rereading every trace must be able to find it again.
    A call that never connected has no conversation to find and is not looked for.
    """

    def call_for(call_ref: str) -> PhoneCall | None:
        for path in sorted(directory.glob("run-*.json")):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if (payload.get("record") or {}).get("call_ref") != call_ref or not payload.get(
                "phone"
            ):
                continue
            if not payload["phone"].get("stream_started_at_unix"):
                return None
            call = PhoneCall.from_log(call_ref, payload["phone"])
            if call is None:
                return None
            own = (payload.get("trace") or {}).get("call_ref")
            others = claimed_in(directory) - {str(own or "")}
            return replace(call, exclude=frozenset(others))
        return None

    return call_for


def claimed_in(directory: Path) -> set[str]:
    """The platform's conversation ids that runs already in a directory were graded against."""
    ids: set[str] = set()
    for path in sorted(directory.glob("run-*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue  # a torn file claims nothing; the report names it
        trace = payload.get("trace") if isinstance(payload, dict) else None
        if isinstance(trace, dict) and trace.get("call_ref"):
            ids.add(str(trace["call_ref"]))
    return ids
