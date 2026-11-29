"""Which agent, and which version of it, a call was made to: read from the call's own trace.

Every adapter already fetches the provider's record of the call. The version is
read from that same JSON, so the answer is the one the platform stamped on the
call, at the time of the call. It is never filled in from anywhere else:

- not from ``--target-version``, which is the operator's label for a batch;
- not from an earlier call in the batch, or from the same call's neighbours;
- not from a later ``GET`` of the agent, which shows what the agent is now.

When the trace does not say, ``agent_version`` is ``None`` and
``version_unknown_reason`` says why. Never ``""``, never ``0``.

The block (``provider_meta`` on the run record)::

    {"provider": "elevenlabs" | "retell" | "vapi" | None,
     "agent_id": str | None, "agent_version": str | None, "branch_id": str | None,
     "version_source": "elevenlabs:version_id" | ... | None,
     "version_unknown_reason": str | None,
     "versions_seen": [...]}          # only when the trace named more than one

Versions are kept as strings, so ``3``, ``3.0`` and ``"3"`` are one version. A string is
an opaque id and is only stripped of surrounding space: ``"03"`` is a different version
from ``"3"``, never coerced to a number.

Field names are from the providers' reference pages as read on 28 November 2026
(see each reader's module note). Only the Retell and Vapi fixtures are doc-derived;
the ElevenLabs conversations are recorded shapes and carry no version fields, so
the ElevenLabs tests extend them by hand and say so.

Cost (R6) is in the same block, read the same way, from the call's own trace only::

    {"cost_amount": number | None, "cost_unit": "usd" | "cents" | "credits" | None,
     "cost_final": True | False | None,   # None: nothing says whether it is final
     "cost_source": "elevenlabs:metadata.cost_fiat" | ... | None,
     "cost_unknown_reason": str | None}   # always set when cost_amount is None

A missing cost is ``None`` plus a reason, never ``0`` or ``""``. Units are never converted:
cents stay cents. No provider documents when a cost becomes final, so ``cost_final`` is
``None`` wherever nothing says so, and ``False`` only when the provider says the usage was
incomplete (Vapi ``usageComplete: false``): a partial cost, never an exact one. ElevenLabs
``metadata.cost`` is an integer whose unit the reference page does not give, so it is not
recorded (not as credits, not as anything). Reference pages, read 29 November 2026:
https://elevenlabs.io/docs/api-reference/conversations/get,
https://docs.retellai.com/api-references/get-call,
https://docs.vapi.ai/api-reference/calls/get.
"""

from __future__ import annotations

import math
from typing import Any

COST_UNITS = ("usd", "cents", "credits")


def _text(value: Any) -> str | None:
    """A provider id as text. Absent, null and empty are all 'not given'."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dict | list):
        return None
    if isinstance(value, float) and value.is_integer():
        # 3.0 is version 3. A string is an opaque id and stays as given: "03" is not "3".
        return str(int(value))
    text = str(value).strip()
    return text or None


def cost_block(
    amount: Any,
    unit: str,
    final: bool | None,
    source: str,
    reason: str | None = None,
) -> dict[str, Any]:
    """The cost keys. An amount that is not a plain non-negative number is unknown, not 0."""
    ok = (
        isinstance(amount, int | float)
        and not isinstance(amount, bool)
        and math.isfinite(amount)
        and amount >= 0
        and unit in COST_UNITS
    )
    if not ok:
        return {
            "cost_amount": None,
            "cost_unit": None,
            "cost_final": None,
            "cost_source": None,
            "cost_unknown_reason": reason or f"{source} is not a usable amount ({amount!r})",
        }
    return {
        "cost_amount": amount,
        "cost_unit": unit,
        "cost_final": final,
        "cost_source": source,
        "cost_unknown_reason": None,
    }


def no_cost(reason: str) -> dict[str, Any]:
    return cost_block(None, "", None, "", reason)


def make(
    provider: str | None,
    *,
    agent_id: Any = None,
    version: Any = None,
    branch_id: Any = None,
    source: str | None = None,
    reason: str | None = None,
    seen: list[str] | None = None,
    cost: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One block. A version with no source, or no version with no reason, is not allowed."""
    shown = _text(version)
    block: dict[str, Any] = {
        "provider": provider,
        "agent_id": _text(agent_id),
        "agent_version": shown,
        "branch_id": _text(branch_id),
        "version_source": source if shown is not None else None,
        "version_unknown_reason": None
        if shown is not None
        else (reason or "the provider's record does not state a version"),
    }
    block.update(cost or no_cost("the provider's record was not read for a cost"))
    if seen:
        block["versions_seen"] = seen
    return block


def unknown(reason: str, provider: str | None = None) -> dict[str, Any]:
    """No trace, or nothing in it, to read a version from."""
    return make(provider, reason=reason, cost=no_cost(reason))


def elevenlabs_cost(conversation: dict[str, Any]) -> dict[str, Any]:
    """``metadata.cost_fiat`` (USD, nullable). ``metadata.cost`` has no documented unit: unused."""
    meta = conversation.get("metadata")
    fiat = meta.get("cost_fiat") if isinstance(meta, dict) else None
    if fiat is None:
        extra = (
            "; metadata.cost is present but its unit is not documented, so it is not used"
            if isinstance(meta, dict) and meta.get("cost") is not None
            else ""
        )
        return no_cost("the conversation has no metadata.cost_fiat (null or absent)" + extra)
    return cost_block(fiat, "usd", None, "elevenlabs:metadata.cost_fiat")


def from_elevenlabs(conversation: dict[str, Any]) -> dict[str, Any]:
    """``version_id`` / ``branch_id`` / ``agent_id`` of a conversation.

    The top level and each agent turn's ``agent_metadata`` can both carry them.
    When they disagree the call is recorded as unknown with every value seen,
    not as either one.
    """
    block = _from_elevenlabs_version(conversation)
    block.update(elevenlabs_cost(conversation))
    return block


def _from_elevenlabs_version(conversation: dict[str, Any]) -> dict[str, Any]:
    top = _text(conversation.get("version_id"))
    branch_top = _text(conversation.get("branch_id"))
    agent = _text(conversation.get("agent_id"))
    turn_versions: list[str] = []
    turn_branches: list[str] = []
    for turn in conversation.get("transcript") or []:
        meta = turn.get("agent_metadata") if isinstance(turn, dict) else None
        if not isinstance(meta, dict):
            continue
        for key, into in (("version_id", turn_versions), ("branch_id", turn_branches)):
            found = _text(meta.get(key))
            if found is not None:
                into.append(found)
        agent = agent or _text(meta.get("agent_id"))
    seen = sorted({v for v in [top, *turn_versions] if v is not None})
    seen_branches = sorted({b for b in [branch_top, *turn_branches] if b is not None})
    if len(seen) > 1:
        return make(
            "elevenlabs",
            agent_id=agent,
            branch_id=seen_branches[0] if len(seen_branches) == 1 else None,
            reason=(
                "the conversation names more than one version: "
                + ", ".join(seen)
                + (" (top level " + top + ")" if top else " (none at the top level)")
            ),
            seen=seen,
        )
    branch = seen_branches[0] if len(seen_branches) == 1 else None
    if len(seen_branches) > 1:
        return make(
            "elevenlabs",
            agent_id=agent,
            reason="the conversation names more than one branch: " + ", ".join(seen_branches),
            seen=seen,
        )
    if top is not None:
        return make(
            "elevenlabs",
            agent_id=agent,
            version=top,
            branch_id=branch,
            source="elevenlabs:version_id",
        )
    if seen:
        return make(
            "elevenlabs",
            agent_id=agent,
            version=seen[0],
            branch_id=branch,
            source="elevenlabs:transcript.agent_metadata.version_id",
        )
    return make(
        "elevenlabs",
        agent_id=agent,
        branch_id=branch,
        reason="the conversation has no version_id (top level or in agent_metadata)",
    )


def retell_cost(call: dict[str, Any]) -> dict[str, Any]:
    """``call_cost.combined_cost``, in CENTS."""
    found = call.get("call_cost")
    combined = found.get("combined_cost") if isinstance(found, dict) else None
    if combined is None:
        return no_cost("the call has no call_cost.combined_cost")
    return cost_block(combined, "cents", None, "retell:call_cost.combined_cost")


def from_retell(call: dict[str, Any]) -> dict[str, Any]:
    version = call.get("agent_version")
    return make(
        "retell",
        agent_id=call.get("agent_id"),
        version=version,
        source="retell:agent_version",
        reason="the call has no agent_version",
        cost=retell_cost(call),
    )


def _incomplete(node: Any) -> bool:
    """Any ``usageComplete: false`` anywhere in a ``costs`` list (only ModelCost carries it)."""
    if isinstance(node, dict):
        return node.get("usageComplete") is False or any(_incomplete(v) for v in node.values())
    if isinstance(node, list):
        return any(_incomplete(v) for v in node)
    return False


def _vapi_cost(holders: list[dict[str, Any]]) -> dict[str, Any]:
    """``cost`` in USD. Incomplete usage anywhere makes it partial (``cost_final`` False)."""
    amount = next((h["cost"] for h in holders if h.get("cost") is not None), None)
    if amount is None:
        return no_cost("the call record has no cost")
    partial = any(_incomplete(h.get("costs")) for h in holders)
    return cost_block(amount, "usd", False if partial else None, "vapi:cost")


def from_vapi(payload: dict[str, Any]) -> dict[str, Any]:
    """``assistantId`` + ``assistantVersion``, or ``squadId`` + ``squadVersion``.

    A null version means the call follows the latest one. That is not a version:
    it is recorded as unknown, with that reason.

    Where each field lives (Vapi docs and server-sdk-python): the end-of-call-report webhook
    has ``message.assistantVersion`` at the top of ``message`` and no ``squadVersion``; ids
    exist only on ``message.call``, which may be incomplete. ``GET /call/{id}`` has all four
    on the call itself. ``costBreakdown`` exists only on that GET, never on the webhook, and
    ``usageComplete`` lives on a ``costs[]`` ModelCost entry.
    """
    holders = [payload]
    inner = payload.get("message")
    if isinstance(inner, dict):
        holders.append(inner)
    for holder in list(holders):
        call = holder.get("call")
        if isinstance(call, dict):
            holders.append(call)

    def find(key: str) -> Any:
        for holder in holders:
            if holder.get(key) is not None:
                return holder[key]
        return None

    cost = _vapi_cost(holders)
    # The webhook carries ``assistantVersion`` on the report message itself, while the id exists
    # only on ``message.call``, which Vapi documents as possibly incomplete. So a version alone
    # names the call: it is recorded with no agent id rather than dropped.
    named = [
        k
        for k in ("assistant", "squad")
        if _text(find(f"{k}Id")) is not None or _text(find(f"{k}Version")) is not None
    ]
    # A call that names both is read from whichever has a version; the assistant first.
    named.sort(key=lambda k: _text(find(f"{k}Version")) is None)
    for kind in named[:1]:
        agent = find(f"{kind}Id")
        version = find(f"{kind}Version")
        return make(
            "vapi",
            agent_id=agent,
            version=version,
            source=f"vapi:{kind}Version",
            reason=(
                f"{kind}Version is null: the call follows the latest {kind}, which is not a version"
            ),
            cost=cost,
        )
    return make(
        "vapi",
        reason="the call names no assistantId or squadId (an inline assistant, or not given)",
        cost=cost,
    )


def group_key(meta: dict[str, Any] | None) -> tuple[str, str, str, str]:
    """(provider, agent_id, version, branch) with '' where unknown. Unknown is its own group."""
    meta = meta or {}
    return (
        str(meta.get("provider") or ""),
        str(meta.get("agent_id") or ""),
        str(meta.get("agent_version") or ""),
        str(meta.get("branch_id") or ""),
    )


def is_known(meta: dict[str, Any] | None) -> bool:
    return bool(meta) and meta.get("agent_version") is not None  # type: ignore[union-attr]


def label(meta: dict[str, Any] | None, reason: str | None = None) -> str:
    """One line for a group: what it is, or why nothing is known (``reason`` overrides)."""
    meta = meta or {}
    where = "/".join(
        part for part in (str(meta.get("provider") or ""), str(meta.get("agent_id") or "")) if part
    )
    if is_known(meta):
        branch = f", branch {meta['branch_id']}" if meta.get("branch_id") else ""
        return f"{where or 'agent'} version {meta['agent_version']}{branch}"
    reason = reason or meta.get("version_unknown_reason") or "not recorded for this run"
    return f"{where + ' ' if where else ''}version UNKNOWN ({reason})"


def for_run(
    trace: dict[str, Any] | Any | None,
    *,
    trace_error: str = "",
    had_reader: bool = True,
    fake_leg: bool = False,
) -> dict[str, Any]:
    """The block to store on a run: the trace's own, or unknown with the reason there is none.

    ``trace`` is a ``Trace``. The fake leg is the case ``had_reader`` is for: a scripted
    stand-in has no provider and no trace, so its calls are unknown by construction.
    """
    if fake_leg:
        # Whatever the script supplies as a trace, there is no provider behind it.
        return unknown("fake leg: a scripted stand-in for an agent, so there is no provider record")
    found = getattr(trace, "provider_meta", None) if trace is not None else None
    if isinstance(found, dict):
        return dict(found)
    if trace is not None:
        return unknown("the trace reader did not read a provider record of the call")
    if trace_error:
        return unknown(f"no trace was read, so no provider record: {trace_error}")
    if not had_reader:
        return unknown(
            "no provider trace: this leg has no trace reader (a fake leg, or --no-trace)"
        )
    return unknown(
        "no trace was read for this call (it did not connect, or gave no call reference)"
    )
