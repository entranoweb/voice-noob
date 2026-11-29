"""A bearer credential in a URL query must not reach a log line or a Sentry event.

The dashboard JWT and the carrier stream token both travel as ``token=`` on a
websocket URL, because a browser cannot set a header on one and the carrier
only gives us a URL. Every place that prints or ships a request URL is covered
here with the raw secret and an assertion that it is gone.
"""

from __future__ import annotations

import io
import logging
import logging.config
from typing import Any

import jwt
import pytest
import structlog
from starlette.requests import Request

from app.api.telephony import build_telnyx_stream_url
from app.core.log_redaction import install_stdlib_redaction, redact_event_dict
from app.core.sentry import scrub_breadcrumb, scrub_event
from app.core.url_redaction import (
    REDACTED,
    SENSITIVE_QUERY_PARAMS,
    AccessLogRedactionFilter,
    install_access_log_redaction,
    redact_query_secrets,
)

JWT = jwt.encode({"sub": "7"}, "k" * 32, algorithm="HS256")
TICKET = "tkt_Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MA"
OTHER_SECRET = "s3cretValue-9f2c"


def _stream_url() -> tuple[str, str]:
    """A real Telnyx stream URL, and the token inside it."""
    request = Request(
        {
            "type": "http",
            "scheme": "https",
            "server": ("api.example.test", 443),
            "path": "/webhooks/telnyx/voice",
            "headers": [(b"host", b"api.example.test")],
            "query_string": b"",
        }
    )
    url = build_telnyx_stream_url(request, "agent-1", call_id="call-1")
    token = url.split("token=")[1].split("&")[0]
    return url, token


class TestRedactQuerySecrets:
    def test_masks_the_value_and_keeps_the_rest(self) -> None:
        out = redact_query_secrets(f"/ws/realtime/a?workspace_id=w1&token={JWT}&x=1")
        assert JWT not in out
        assert out == f"/ws/realtime/a?workspace_id=w1&token={REDACTED}&x=1"

    @pytest.mark.parametrize("name", sorted(SENSITIVE_QUERY_PARAMS))
    def test_every_listed_parameter(self, name: str) -> None:
        for text in (f"/p?{name}={OTHER_SECRET}", f"/p?a=1&{name.upper()}={OTHER_SECRET}&b=2"):
            assert OTHER_SECRET not in redact_query_secrets(text)

    def test_the_list_is_explicit_and_covers_the_known_carriers_of_secrets(self) -> None:
        assert {"token", "access_token", "ticket", "signature"} <= SENSITIVE_QUERY_PARAMS

    def test_ordinary_parameters_are_untouched(self) -> None:
        text = "/ws/telephony/telnyx/a?call_id=abc&direction=inbound&tokens_used=5"
        assert redact_query_secrets(text) == text

    def test_percent_encoded_value_and_fragment_end(self) -> None:
        out = redact_query_secrets("/p?token=a%2Bb%3D%3D#frag")
        assert out == f"/p?token={REDACTED}#frag"

    def test_a_bare_jwt_is_masked_wherever_it_appears(self) -> None:
        assert JWT not in redact_query_secrets(f"rejected credential {JWT} for user")

    def test_quoted_access_log_form(self) -> None:
        out = redact_query_secrets(f'"GET /ws?token={OTHER_SECRET}" 403')
        assert out == f'"GET /ws?token={REDACTED}" 403'

    def test_non_text_is_returned_as_text_without_raising(self) -> None:
        assert redact_query_secrets(None) == "None"  # type: ignore[arg-type]


class TestAccessLogs:
    """uvicorn and gunicorn print the request line, query string included."""

    def _capture(self, name: str) -> io.StringIO:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger = logging.getLogger(name)
        # Prove the wrapper alone does the work, not a filter another test installed.
        for f in [f for f in logger.filters if isinstance(f, AccessLogRedactionFilter)]:
            logger.removeFilter(f)
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        self.addCleanup = (logger, handler)
        return stream

    def teardown_method(self) -> None:
        pair = getattr(self, "addCleanup", None)
        if pair:
            pair[0].removeHandler(pair[1])

    def test_uvicorn_access_line_through_the_global_wrapper(self) -> None:
        install_stdlib_redaction()
        stream = self._capture("uvicorn.access")
        logging.getLogger("uvicorn.access").info(
            '%s - "%s %s HTTP/%s" %d',
            "203.0.113.5:4000",
            "GET",
            f"/ws/realtime/a?workspace_id=w&token={JWT}",
            "1.1",
            101,
        )
        assert JWT not in stream.getvalue()
        assert "/ws/realtime/a" in stream.getvalue()

    def test_filter_alone_masks_a_record_built_without_the_wrapper(self) -> None:
        """A record made by ``LogRecord`` skips ``makeRecord``; the filter must not."""
        record = logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            __file__,
            1,
            '%s - "%s %s HTTP/%s" %d',
            ("203.0.113.5:4000", "GET", f"/ws/realtime/a?token={JWT}", "1.1", 101),
            None,
        )
        assert AccessLogRedactionFilter().filter(record) is True
        assert JWT not in record.getMessage()

    def test_filter_survives_uvicorns_own_logging_config(self) -> None:
        """``uvicorn.run`` applies its dictConfig at startup, which clears filters
        added at import. Installing again afterwards has to stick."""
        from uvicorn.config import LOGGING_CONFIG

        logging.config.dictConfig(LOGGING_CONFIG)
        install_access_log_redaction()
        logger = logging.getLogger("uvicorn.access")
        assert any(isinstance(f, AccessLogRedactionFilter) for f in logger.filters)
        install_access_log_redaction()  # idempotent
        assert sum(isinstance(f, AccessLogRedactionFilter) for f in logger.filters) == 1
        assert any(
            isinstance(f, AccessLogRedactionFilter)
            for f in logging.getLogger("gunicorn.access").filters
        )

    def test_gunicorn_access_format_line(self) -> None:
        install_stdlib_redaction()
        stream = self._capture("gunicorn.access")
        logging.getLogger("gunicorn.access").info(
            '%s - - [x] "GET /ws/realtime/a?token=%s HTTP/1.1" 101 0 "-" "ua" 5', "203.0.113.5", JWT
        )
        assert JWT not in stream.getvalue()


class TestStructlogAndTelephonyUrls:
    def test_structlog_event_carrying_a_url(self) -> None:
        out = redact_event_dict(
            None, "info", {"event": "x", "url": f"/ws/realtime/a?token={JWT}", "n": 1}
        )
        assert JWT not in str(out)

    def test_structlog_exception_text_carrying_a_url(self) -> None:
        out = redact_event_dict(
            None, "error", {"event": "x", "exception": f"Error at wss://h/ws?ticket={TICKET}"}
        )
        assert TICKET not in str(out)

    def test_the_telnyx_stream_token_is_masked_in_the_url_the_webhook_builds(self) -> None:
        url, token = _stream_url()
        assert token
        assert token in url
        assert token not in redact_query_secrets(url)
        out = redact_event_dict(None, "info", {"event": "answering", "stream_url": url})
        assert token not in str(out)
        assert "call_id=call-1" in str(out)

    def test_structlog_rendered_json_line(self) -> None:
        url, token = _stream_url()
        stream = io.StringIO()
        saved = structlog.get_config()  # global: restore it, other tests read it
        try:
            structlog.configure(
                processors=[redact_event_dict, structlog.processors.JSONRenderer()],
                logger_factory=structlog.PrintLoggerFactory(stream),
                cache_logger_on_first_use=False,
            )
            structlog.get_logger().info("stream_url_built", url=url)
        finally:
            structlog.configure(**saved)
        assert token not in stream.getvalue()


def _event(secret: str) -> dict[str, Any]:
    url = f"https://api.example.test/ws/realtime/a?workspace_id=w&token={secret}"
    return {
        "message": f"connection to {url} failed",
        "logentry": {"message": "bad url %s", "params": [url]},
        "request": {
            "url": url,
            "query_string": f"workspace_id=w&token={secret}",
            "headers": {"Host": "api.example.test"},
        },
        "exception": {"values": [{"type": "Err", "value": f"refused wss://h/ws?token={secret}"}]},
        "extra": {"target": f"/ws/realtime/a?token={secret}", "note": f"ticket={secret}"},
        "breadcrumbs": {
            "values": [
                {
                    "type": "http",
                    "category": "httplib",
                    "message": f"GET /ws?token={secret}",
                    "data": {"url": f"/ws?token={secret}", "http.query": f"token={secret}"},
                },
                {"type": "default", "category": "uvicorn.access", "message": f"token={secret}"},
            ]
        },
        "transaction": f"/ws/realtime/a?token={secret}",
    }


class TestSentry:
    @pytest.mark.parametrize("secret", [JWT, TICKET, _stream_url()[1]])
    def test_the_secret_is_absent_from_the_whole_event(self, secret: str) -> None:
        out = scrub_event(_event(secret), {})
        assert out is not None
        assert secret not in repr(out)

    def test_the_event_still_says_what_happened(self) -> None:
        out = scrub_event(_event(JWT), {})
        assert out is not None
        assert "/ws/realtime/a" in out["request"]["url"]
        assert out["request"]["headers"] == {"Host": "api.example.test"}

    def test_before_breadcrumb_hook_alone(self) -> None:
        crumb = {
            "type": "http",
            "category": "httplib",
            "message": f"GET /ws?token={JWT}",
            "data": {"url": f"https://h/ws?token={JWT}&x=1", "method": "GET"},
        }
        out = scrub_breadcrumb(crumb, {})
        assert JWT not in repr(out)
        assert out["data"]["method"] == "GET"
