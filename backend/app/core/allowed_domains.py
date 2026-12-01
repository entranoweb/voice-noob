"""Validation of an agent's embed allow-list on the way in.

``site_allowed`` and ``frame_ancestors`` (``app.core.embed_session``) compare a
site's host name against each entry, and silently drop an entry that is not
plainly a host. So an entry saved as ``https://x.example/path`` protects nothing
and looks as if it does. This refuses such entries when they are saved. The
dashboard applies the same rules before it sends a list.
"""

from __future__ import annotations

import re

MAX_ALLOWED_DOMAINS = 50
_MAX_HOST_LENGTH = 253

# Same shape as the matcher's _HOST_PATTERN in app.core.embed_session.
_HOST = re.compile(r"^(\*\.)?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*$")


def normalize_allowed_domain(raw: str) -> str:
    """One entry as stored: lowercase host, or ``*.host``. Raises ``ValueError``."""
    value = raw.strip().lower()
    if not value:
        raise ValueError("Allowed domain must not be empty")
    if "://" in value or "/" in value or "?" in value or "#" in value:
        raise ValueError(f"Allowed domain {raw!r} must be a host name only, with no scheme or path")
    if ":" in value:
        raise ValueError(f"Allowed domain {raw!r} must not include a port")

    wildcard = value.startswith("*.")
    host = value[2:] if wildcard else value
    if "*" in host:
        raise ValueError(
            f"Allowed domain {raw!r}: a wildcard is only allowed as a leading '*.', "
            "as in '*.example.com'"
        )
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValueError(f"Allowed domain {raw!r} is not a valid host name") from exc
    if wildcard and "." not in host:
        raise ValueError(f"Allowed domain {raw!r}: a wildcard needs a full domain after it")

    result = f"*.{host}" if wildcard else host
    if len(result) > _MAX_HOST_LENGTH or not _HOST.fullmatch(result):
        raise ValueError(f"Allowed domain {raw!r} is not a valid host name")
    return result


def normalize_allowed_domains(raw: list[str]) -> list[str]:
    """The list as stored: each entry normalised, duplicates dropped, order kept."""
    result: list[str] = []
    for entry in raw:
        domain = normalize_allowed_domain(entry)
        if domain not in result:
            result.append(domain)
    if len(result) > MAX_ALLOWED_DOMAINS:
        raise ValueError(f"At most {MAX_ALLOWED_DOMAINS} allowed domains")
    return result


def merge_allowed_domains(requested: list[str], stored: list[str]) -> list[str]:
    """The list to store when ``requested`` replaces ``stored``.

    An entry that is exactly one already stored is kept as it is, even if today's
    rules would refuse it: lists saved before the validator existed can hold
    entries like a URL, and the only way to get rid of them is to send the list
    back without them, one at a time. Every other entry is a new one and is
    validated strictly, as in ``normalize_allowed_domains``. Raises ``ValueError``.
    """
    known = set(stored)
    result: list[str] = []
    for entry in requested:
        domain = entry if entry in known else normalize_allowed_domain(entry)
        if domain not in result:
            result.append(domain)
    if len(result) > MAX_ALLOWED_DOMAINS and len(result) > len(stored):
        raise ValueError(f"At most {MAX_ALLOWED_DOMAINS} allowed domains")
    return result
