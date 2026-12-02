"""Dependency pins that this code's behaviour depends on.

Each constraint here exists because the code uses an API the next major version
removes or changes, so the cap is tested against the behaviour, not just the text.
"""

from __future__ import annotations

import importlib
import inspect
import runpy
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.version import Version

from app.core.sentry import sentry_init_kwargs

BACKEND = Path(__file__).resolve().parents[2]


def _requirement(name: str) -> Requirement:
    deps = tomllib.loads((BACKEND / "pyproject.toml").read_text())["project"]["dependencies"]
    found = [Requirement(d) for d in deps if Requirement(d).name == name]
    assert len(found) == 1, f"{name} must be declared exactly once"
    return found[0]


def test_sentry_excludes_major_3() -> None:
    # Sentry 3 removes send_default_pii, include_local_variables and
    # before_send_transaction, which scrub_event relies on.
    spec = _requirement("sentry-sdk").specifier
    assert not spec.contains(Version("3.0.0"))
    assert spec.contains(Version("2.68.1"))


def test_sentry_scrubbing_options_are_accepted_by_the_installed_sdk() -> None:
    """The installed SDK must still honour every PII option we pass."""
    import sentry_sdk
    from sentry_sdk.consts import ClientConstructor

    accepted = set(inspect.signature(ClientConstructor.__init__).parameters)
    settings: Any = type(
        "S",
        (),
        {"SENTRY_DSN": "", "SENTRY_ENVIRONMENT": "t", "SENTRY_TRACES_SAMPLE_RATE": 0.0},
    )()
    missing = set(sentry_init_kwargs(settings)) - accepted
    assert not missing, f"sentry-sdk {sentry_sdk.VERSION} ignores {sorted(missing)}"


def test_sentry_client_scrubs_pii_before_send() -> None:
    """Through a real client: an event with PII reaches the transport scrubbed."""
    import sentry_sdk

    sent: list[dict[str, Any]] = []
    settings: Any = type(
        "S",
        (),
        {
            "SENTRY_DSN": "http://key@127.0.0.1:1/1",
            "SENTRY_ENVIRONMENT": "t",
            "SENTRY_TRACES_SAMPLE_RATE": 0.0,
        },
    )()
    kwargs = sentry_init_kwargs(settings)
    original = kwargs["before_send"]

    def capture(event: Any, hint: Any) -> Any:
        out = original(event, hint)
        if out is not None:
            sent.append(out)
        return None  # never hand it to a transport

    kwargs["before_send"] = capture
    client = sentry_sdk.Client(**kwargs)
    try:
        client.capture_event(
            {
                "message": "caller +447700900123 wrote a@example.com",
                "user": {"email": "a@example.com", "ip_address": "203.0.113.9", "id": "u1"},
                "request": {
                    "url": "https://x.test/ws?token=SECRET",
                    "cookies": {"s": "SECRET"},
                    "query_string": "token=SECRET",
                    "data": {"body": "SECRET"},
                    "headers": {"Authorization": "Bearer SECRET", "Accept": "*/*"},
                },
            }
        )
    finally:
        client.close(timeout=0)
    assert len(sent) == 1
    text = repr(sent[0])
    assert "SECRET" not in text
    assert "447700900123" not in text
    assert "a@example.com" not in text
    assert "203.0.113.9" not in text


def test_telnyx_floor_is_the_api_in_use() -> None:
    spec = _requirement("telnyx").specifier
    assert not spec.contains(Version("2.1.3"))
    assert not spec.contains(Version("5.0.0"))
    assert spec.contains(Version("4.178.0"))


def test_gunicorn_worker_is_not_the_deprecated_uvicorn_path() -> None:
    """The worker is uvicorn-worker's class (or the drain subclass of it), never uvicorn.workers."""
    from uvicorn_worker import UvicornWorker  # type: ignore[import-untyped]

    conf = runpy.run_path(str(BACKEND / "gunicorn.conf.py"))
    module, _, name = conf["worker_class"].rpartition(".")
    assert not module.startswith("uvicorn.workers")
    worker = getattr(importlib.import_module(module), name)
    assert issubclass(worker, UvicornWorker)
    assert all(not c.__module__.startswith("uvicorn.workers") for c in worker.__mro__)
    assert _requirement("uvicorn-worker") is not None


def test_worker_class_loads_without_deprecation_warning() -> None:
    """Importing the configured worker class must not warn (checked in a clean process)."""
    code = (
        "import runpy, warnings, importlib\n"
        "warnings.simplefilter('error', DeprecationWarning)\n"
        f"c = runpy.run_path({str(BACKEND / 'gunicorn.conf.py')!r})['worker_class']\n"
        "mod, _, name = c.rpartition('.')\n"
        "getattr(importlib.import_module(mod), name)\n"
    )
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=BACKEND,
        check=False,
    )
    assert result.returncode == 0, result.stderr
