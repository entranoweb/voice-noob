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

    @pytest.mark.parametrize(
        "text",
        [
            f"/p?%74oken={OTHER_SECRET}",
            f"/p?%54OKEN={OTHER_SECRET}&a=1",
            f"/p?access%5Ftoken={OTHER_SECRET}",
            f"/p?%2574oken={OTHER_SECRET}",
            f"/p?a=1&token%3D{OTHER_SECRET}",
            f"/p/token%3D{OTHER_SECRET}/x",
            f"/p/token%3d{OTHER_SECRET}",
            f"/p?a=1;token={OTHER_SECRET};b=2",
            f"/p?a=1;%74oken={OTHER_SECRET}",
        ],
    )
    def test_encoded_names_separators_and_path_segments(self, text: str) -> None:
        out = redact_query_secrets(text)
        assert OTHER_SECRET not in out
        assert REDACTED in out

    def test_encoded_forms_keep_the_neighbours(self) -> None:
        out = redact_query_secrets(f"/p?a=1;%74oken={OTHER_SECRET};b=2&c=3")
        assert out == f"/p?a=1;%74oken={REDACTED};b=2&c=3"

    def test_an_encoded_harmless_name_is_untouched(self) -> None:
        text = "/p?%63all_id=abc&tokens%5Fused=5"
        assert redact_query_secrets(text) == text

    def test_a_ticket_is_masked_under_any_name(self) -> None:
        ticket = "wst_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v"
        for text in (f"/p?foo={ticket}", f"x {ticket} y", f"/p?t=1&session={ticket}"):
            assert ticket not in redact_query_secrets(text)

    def test_long_runs_do_not_blow_up(self) -> None:
        import time

        start = time.perf_counter()
        redact_query_secrets("a-" * 5000 + "%" * 3000 + "a" * 8000)
        assert time.perf_counter() - start < 1.0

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

    def _render_uvicorn_access(self, with_filter: bool) -> tuple[str, list[str]]:
        """Format a real uvicorn access record through uvicorn's own formatter."""
        from uvicorn.logging import AccessFormatter

        errors: list[str] = []

        class _Handler(logging.StreamHandler):  # type: ignore[type-arg]
            def handleError(self, record: logging.LogRecord) -> None:  # noqa: N802
                errors.append("logging error")

        stream = io.StringIO()
        handler = _Handler(stream)
        handler.setFormatter(
            AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')
        )
        logger = logging.getLogger("uvicorn.access")
        for f in [f for f in logger.filters if isinstance(f, AccessLogRedactionFilter)]:
            logger.removeFilter(f)
        if with_filter:
            logger.addFilter(AccessLogRedactionFilter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        try:
            logger.info(
                '%s - "%s %s HTTP/%s" %d',
                "203.0.113.5:4000",
                "GET",
                f"/ws/realtime/a?workspace_id=w&token={JWT}&%74oken={JWT}",
                "1.1",
                101,
            )
        finally:
            logger.removeHandler(handler)
            for f in [f for f in logger.filters if isinstance(f, AccessLogRedactionFilter)]:
                logger.removeFilter(f)
        return stream.getvalue(), errors

    def test_uvicorns_own_access_formatter_still_renders_with_the_wrapper(self) -> None:
        install_stdlib_redaction()
        line, errors = self._render_uvicorn_access(with_filter=False)
        assert not errors, "uvicorn's AccessFormatter could not format the record"
        assert "GET /ws/realtime/a?workspace_id=w&token=[redacted]" in line
        assert "101 Switching Protocols" in line
        assert JWT not in line

    def test_uvicorns_own_access_formatter_still_renders_with_the_filter(self) -> None:
        install_stdlib_redaction()
        line, errors = self._render_uvicorn_access(with_filter=True)
        assert not errors, "uvicorn's AccessFormatter could not format the record"
        assert JWT not in line
        assert "GET /ws/realtime/a" in line

    def test_filter_keeps_a_tuple_a_tuple_on_a_bare_record(self) -> None:
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1, "%s %s %s %s %d",
            ("c", "GET", f"/ws?token={JWT}", "1.1", 101), None,
        )  # fmt: skip
        AccessLogRedactionFilter().filter(record)
        assert isinstance(record.args, tuple)
        assert len(record.args) == 5
        assert record.args[4] == 101
        assert JWT not in repr(record.args)

    def test_gunicorns_own_access_format_renders_masked(self) -> None:
        """The format gunicorn.conf.py configures, with gunicorn's dict of atoms."""
        import importlib.util
        from pathlib import Path

        spec = importlib.util.spec_from_file_location(
            "_gunicorn_conf", Path(__file__).parents[2] / "gunicorn.conf.py"
        )
        assert spec is not None
        assert spec.loader is not None
        conf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(conf)
        atoms = {
            "h": "203.0.113.5", "l": "-", "u": "-", "t": "[x]", "s": "101", "b": "0",
            "f": "-", "a": "ua", "D": "5",
            "r": f"GET /ws/realtime/a?token={JWT} HTTP/1.1",
        }  # fmt: skip
        install_stdlib_redaction()
        stream = self._capture("gunicorn.access")
        logging.getLogger("gunicorn.access").info(conf.access_log_format, atoms)
        assert JWT not in stream.getvalue()
        assert "GET /ws/realtime/a?token=[redacted] HTTP/1.1" in stream.getvalue()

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
