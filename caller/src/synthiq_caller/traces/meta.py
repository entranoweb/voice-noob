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

R6 (cost per call) adds its own keys to this block. None are here yet.
"""

from __future__ import annotations

from typing import Any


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


def make(
    provider: str | None,
    *,
    agent_id: Any = None,
    version: Any = None,
    branch_id: Any = None,
    source: str | None = None,
    reason: str | None = None,
    seen: list[str] | None = None,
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
    if seen:
        block["versions_seen"] = seen
    return block


def unknown(reason: str, provider: str | None = None) -> dict[str, Any]:
    """No trace, or nothing in it, to read a version from."""
    return make(provider, reason=reason)


def from_elevenlabs(conversation: dict[str, Any]) -> dict[str, Any]:
    """``version_id`` / ``branch_id`` / ``agent_id`` of a conversation.

    The top level and each agent turn's ``agent_metadata`` can both carry them.
    When they disagree the call is recorded as unknown with every value seen,
    not as either one.
    """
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


def from_retell(call: dict[str, Any]) -> dict[str, Any]:
    version = call.get("agent_version")
    return make(
        "retell",
        agent_id=call.get("agent_id"),
        version=version,
        source="retell:agent_version",
        reason="the call has no agent_version",
    )


def from_vapi(payload: dict[str, Any]) -> dict[str, Any]:
    """``assistantId`` + ``assistantVersion``, or ``squadId`` + ``squadVersion``.

    A null version means the call follows the latest one. That is not a version:
    it is recorded as unknown, with that reason.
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

    named = [k for k in ("assistant", "squad") if _text(find(f"{k}Id")) is not None]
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
        )
    return make(
        "vapi",
        reason="the call names no assistantId or squadId (an inline assistant, or not given)",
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
