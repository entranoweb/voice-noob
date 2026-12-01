"""Opaque, signed reference that ties a Telnyx webhook to the call record we made.

Telnyx's outbound dial response carries no call id (``InitiateCallResult`` is
``from``, ``to``, ``status``), so the record cannot be keyed by a provider id at
dial time. It is created first, and its id travels to Telnyx inside the answer
and status-callback URLs as ``call_ref``. The first webhook that brings it back
also carries the real ``CallSid``, which is then written to the record.

The reference is ``<record uuid>.<issued at>.<hmac>``; the HMAC covers the id and
the issue time, and the reference stops working ``CALL_REF_TTL_SECONDS`` after it
was minted (it is only needed until the first webhook binds the carrier's id).
The HMAC (key derived from
``SECRET_KEY`` with its own context) stops anyone who can reach the webhook from
pointing a request at an arbitrary record. It is a lookup key, not a credential:
the request must also pass the Telnyx signature check.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import uuid

from app.core.config import settings

_CONTEXT = b"synthiq-voice/call-ref/v1"
_PARTS = 3
# Dial to first webhook is seconds; this is far past ringing, well inside a day.
CALL_REF_TTL_SECONDS = 3600
# Clock difference tolerated between minting and parsing before a ref counts as from the future.
_MAX_SKEW_SECONDS = 300


def _sign(payload: str) -> str:
    key = hmac.new(settings.SECRET_KEY.encode("utf-8"), _CONTEXT, hashlib.sha256).digest()
    digest = hmac.new(key, payload.encode("ascii"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:16]).rstrip(b"=").decode("ascii")


def mint_call_ref(record_id: uuid.UUID) -> str:
    """URL-safe reference for ``record_id``."""
    issued = str(int(time.time()))
    return f"{record_id}.{issued}.{_sign(f'{record_id}.{issued}')}"


def _record_id(text: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(text)
    except ValueError:
        return None


def _is_fresh(issued: str) -> bool:
    age = time.time() - int(issued)
    return -_MAX_SKEW_SECONDS <= age <= CALL_REF_TTL_SECONDS


def parse_call_ref(ref: str | None) -> uuid.UUID | None:
    """The record id ``ref`` names, or None if it is absent, malformed, forged or expired."""
    parts = ref.split(".") if ref else []
    if len(parts) != _PARTS:
        return None
    record_id = _record_id(parts[0])
    issued, mac = parts[1], parts[2]
    # Attacker-controlled until the HMAC is checked: only plain ASCII reaches _sign
    # and compare_digest (both raise on anything else).
    if record_id is None or not (issued.isascii() and issued.isdigit() and mac.isascii()):
        return None
    if not hmac.compare_digest(_sign(f"{record_id}.{issued}"), mac):
        return None
    return record_id if _is_fresh(issued) else None
