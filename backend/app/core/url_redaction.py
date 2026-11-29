"""Mask credentials that travel in a URL query string.

A browser cannot set a header on a WebSocket and the carrier hands us a URL, so
the dashboard's access token (or a socket ticket) and the carrier stream token
ride in the query: ``/ws/realtime/<id>?token=...``,
``/ws/telephony/telnyx/<id>?token=...``. A query string is then printed by
everything between the client and us: uvicorn's and gunicorn's access log, the
proxy, exception messages, structlog fields and Sentry. Use
:func:`redact_query_secrets` wherever a URL or a line that may contain one is
about to be written or sent. ``app.core.log_redaction.scrub_text`` calls it, so
every stdlib and structlog record and every Sentry string passes through it.

The list of parameter names is explicit on purpose: a heuristic that masks
anything long would also eat ids, and one that masks too little would miss the
next credential someone adds.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote

REDACTED = "[redacted]"

SENSITIVE_QUERY_PARAMS = frozenset(
    {
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "stream_token",
        "ticket",
        "signature",
        "sig",
        "api_key",
        "apikey",
        "client_secret",
        "secret",
        "password",
        "x-amz-signature",
        "x-amz-credential",
        "x-amz-security-token",
    }
)

# A ``name=value`` pair, where the name may be percent-encoded (``%74oken``,
# which Starlette decodes to ``token``) and the ``=`` may be too (``token%3DX``,
# as in a path segment). The name must start a parameter, not be the tail of a
# longer word, so ``tokens_used=5`` and ``call_id=`` are left alone; it is
# decoded before it is compared with the list. The value runs to the next
# separator, quote, space or fragment.
_PAIR = re.compile(
    r"(?<![A-Za-z0-9_%\-])((?:[A-Za-z0-9_\-]|%[0-9A-Fa-f]{2})+?)(=|%3[Dd])([^&\s\"'<>#;]*)"
)
# A JWT wherever it appears (three base64url parts, the first two starting with
# an encoded ``{"``): the dashboard access token, in a log line that never had
# a ``token=`` in front of it.
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*")
# A websocket ticket (``app.core.ws_ticket``) under whatever name it travels.
_TICKET = re.compile(r"\bwst_[A-Za-z0-9_-]{16,}")


def _is_sensitive_name(name: str) -> bool:
    for _ in range(2):  # a double-encoded name is still a name
        name = unquote(name)
    return name.lower() in SENSITIVE_QUERY_PARAMS


def _mask_pair(m: re.Match[str]) -> str:
    if not _is_sensitive_name(m.group(1)):
        return m.group(0)
    return f"{m.group(1)}{m.group(2)}{REDACTED}"


ACCESS_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error", "gunicorn.access", "gunicorn.error")


def redact_query_secrets(text: object) -> str:
    """``text`` with the value of every sensitive query parameter masked.

    Works on a URL, a request line, a query string alone, or free text that
    contains any of them. Never raises.
    """
    raw = text if isinstance(text, str) else str(text)
    raw = _PAIR.sub(_mask_pair, raw)
    return _TICKET.sub(REDACTED, _JWT.sub(REDACTED, raw))


def redact_log_args(args: object) -> object:
    """Mask each string in a record's tuple arguments, keeping it a tuple.

    uvicorn's ``AccessFormatter`` unpacks ``record.args`` into five names, so an
    access record's arguments must stay a 5-tuple.
    """
    if isinstance(args, tuple):
        return tuple(redact_query_secrets(a) if isinstance(a, str) else a for a in args)
    return args


class AccessLogRedactionFilter(logging.Filter):
    """Mask query secrets in a record before any handler formats it.

    uvicorn passes the request target as a tuple argument and its formatter
    unpacks that tuple, so a tuple stays a tuple (each string masked). Any other
    shape (gunicorn's dict) is formatted once and the arguments dropped.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and record.args:
            # The message is a template (``token=%s``): masking it would eat the
            # placeholder. Only the arguments carry values.
            record.args = redact_log_args(record.args)  # type: ignore[assignment]
            return True
        try:
            message = record.getMessage()
        except Exception:
            message = f"{record.msg} {record.args}"
        record.msg = redact_query_secrets(message)
        record.args = None
        return True


def install_access_log_redaction() -> None:
    """Put the filter on uvicorn's and gunicorn's loggers. Safe to call repeatedly.

    ``uvicorn.run`` and gunicorn apply their own logging configuration when the
    server starts, which clears filters added earlier, so call this once at
    import and again from the application's startup, which runs after it.
    """
    for name in ACCESS_LOGGERS:
        logger = logging.getLogger(name)
        if not any(isinstance(f, AccessLogRedactionFilter) for f in logger.filters):
            logger.addFilter(AccessLogRedactionFilter())
