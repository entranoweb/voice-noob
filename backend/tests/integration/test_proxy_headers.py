"""Client address behind a reverse proxy, with a real gunicorn process.

gunicorn (UvicornWorker) hands ``forwarded_allow_ips`` to uvicorn's
ProxyHeadersMiddleware, which rewrites the client address from X-Forwarded-For
only when the connecting peer is trusted. The rate limiter and the audit trail
both read that rewritten address.

Addresses: the whole 127.0.0.0/8 block is local on Linux, so each actor gets
its own source address and the server sees real, distinct peers:

* 127.0.0.2, 127.0.0.3  clients
* 127.0.0.5             the proxy (not loopback as far as the default
                         ``127.0.0.1,::1`` trust is concerned)

The proxy here is a script acting as one: it appends the peer it saw to
X-Forwarded-For, as Traefik does, and forwards.
"""

import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]
PROXY_ADDR = "127.0.0.5"
CLIENT_A = "127.0.0.2"
CLIENT_B = "127.0.0.3"

pytestmark = pytest.mark.skipif(
    sys.platform != "linux", reason="uses 127.0.0.0/8 source addresses (Linux)"
)


def _free_port() -> int:
    with closing(socket.socket()) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


STARTUP_ATTEMPTS = 5
PROBE_ID = "proxy-probe"


class _PortTakenError(RuntimeError):
    """gunicorn could not bind the port it was given."""


def _stop(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    if proc.stderr:
        proc.stderr.close()


def _start_on(port: int, env: dict[str, str]) -> subprocess.Popen[bytes]:
    """Start gunicorn on ``port`` and return it once it answers as *our* app.

    Picking a free port and binding it later is a race: another process can take
    it in between. Either gunicorn exits with "Address already in use" (raised
    as ``_PortTakenError`` so the caller picks another port), or the other process is
    already listening, and a bare connect would succeed against the wrong
    server. So readiness is an HTTP answer only the probe app gives.
    """
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "gunicorn",
            "-c",
            "gunicorn.conf.py",
            "tests.support.proxy_probe:app",
        ],
        cwd=BACKEND,
        env={**env, "GUNICORN_BIND": f"127.0.0.1:{port}"},
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    ready = False
    try:
        deadline = time.time() + 30
        while time.time() < deadline:
            if proc.poll() is not None:
                err = proc.stderr.read().decode() if proc.stderr else ""
                if "Address already in use" in err or "Connection in use" in err:
                    raise _PortTakenError(err[-500:])
                raise RuntimeError(f"gunicorn exited early: {err[-2000:]}")
            try:
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
                conn.request("GET", "/ready")
                resp = conn.getresponse()
                body = resp.read()
                conn.close()
                if resp.status == 200 and PROBE_ID.encode() in body:
                    ready = True
                    return proc
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(0.2)
    finally:
        if not ready:
            _stop(proc)
    raise RuntimeError("gunicorn did not start")


@contextmanager
def gunicorn_server(trusted: str | None) -> Iterator[int]:
    env = {
        k: v for k, v in os.environ.items() if k not in ("TRUSTED_PROXY_IPS", "FORWARDED_ALLOW_IPS")
    }
    if trusted is not None:
        env["TRUSTED_PROXY_IPS"] = trusted
    env.update(GUNICORN_WORKERS="1", GUNICORN_LOG_LEVEL="warning")
    for attempt in range(STARTUP_ATTEMPTS):
        port = _free_port()
        try:
            proc = _start_on(port, env)
            break
        except _PortTakenError:
            if attempt == STARTUP_ATTEMPTS - 1:
                raise
    try:
        yield port
    finally:
        _stop(proc)


def _make_proxy(upstream_port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            peer = self.client_address[0]
            existing = self.headers.get("X-Forwarded-For")
            xff = f"{existing}, {peer}" if existing else peer  # append, like Traefik
            conn = http.client.HTTPConnection(
                "127.0.0.1", upstream_port, source_address=(PROXY_ADDR, 0), timeout=10
            )
            conn.request("GET", self.path, headers={"X-Forwarded-For": xff})
            resp = conn.getresponse()
            body = resp.read()
            self.send_response(resp.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            conn.close()

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def _get(
    port: int, source: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str | None]]:
    conn = http.client.HTTPConnection("127.0.0.1", port, source_address=(source, 0), timeout=10)
    conn.request("GET", "/probe", headers=headers or {})
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw)
    except ValueError:
        return resp.status, {}


@pytest.fixture
def proxy_for() -> Iterator[Callable[[int], int]]:
    servers: list[ThreadingHTTPServer] = []

    def start(upstream: int) -> int:
        server = _make_proxy(upstream)
        servers.append(server)
        return int(server.server_address[1])

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def test_two_clients_through_a_trusted_proxy_get_separate_buckets(
    proxy_for: Callable[[int], int],
) -> None:
    with gunicorn_server(trusted=PROXY_ADDR) as port:
        pport = proxy_for(port)
        statuses_a = [_get(pport, CLIENT_A)[0] for _ in range(4)]
        status_b, body_b = _get(pport, CLIENT_B)
    assert statuses_a == [200, 200, 200, 429]  # A used its three
    assert status_b == 200  # B has its own bucket
    assert body_b == {"limiter_key": CLIENT_B, "audit_ip": CLIENT_B}


def test_without_the_setting_every_client_shares_the_proxys_bucket(
    proxy_for: Callable[[int], int],
) -> None:
    # The finding (H6): the proxy is not loopback, so by default nothing it
    # says is believed, and all clients are one peer.
    with gunicorn_server(trusted=None) as port:
        pport = proxy_for(port)
        results = [_get(pport, CLIENT_A)[0] for _ in range(3)]
        status_b, _ = _get(pport, CLIENT_B)
    assert results == [200, 200, 200]
    assert status_b == 429


def test_client_supplied_header_through_an_appending_proxy_cannot_pick_a_bucket(
    proxy_for: Callable[[int], int],
) -> None:
    with gunicorn_server(trusted=PROXY_ADDR) as port:
        pport = proxy_for(port)
        outcomes = []
        for i in range(4):
            status, body = _get(pport, CLIENT_A, {"X-Forwarded-For": f"203.0.113.{i}"})
            outcomes.append((status, body.get("limiter_key"), body.get("audit_ip")))
    assert [o[0] for o in outcomes] == [200, 200, 200, 429]
    for _, key, audit in outcomes[:3]:
        assert key == audit == CLIENT_A


def test_direct_clients_header_is_ignored_when_not_trusted() -> None:
    # No proxy: the client talks to gunicorn itself from 127.0.0.2, which the
    # default (loopback only) does not trust.
    with gunicorn_server(trusted=None) as port:
        outcomes = [_get(port, CLIENT_A, {"X-Forwarded-For": f"203.0.113.{i}"}) for i in range(4)]
    assert [o[0] for o in outcomes] == [200, 200, 200, 429]
    assert all(o[1]["limiter_key"] == CLIENT_A == o[1]["audit_ip"] for o in outcomes[:3])


def test_default_trusts_loopback_proxy() -> None:
    # A proxy on the same host (127.0.0.1) is the one thing trusted with no setting.
    with gunicorn_server(trusted=None) as port:
        status, body = _get(port, "127.0.0.1", {"X-Forwarded-For": "198.51.100.7"})
    assert status == 200
    assert body == {"limiter_key": "198.51.100.7", "audit_ip": "198.51.100.7"}


def test_a_port_taken_between_pick_and_start_is_retried_on_another(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The race itself: the port the helper picked is taken before gunicorn binds.
    # A listener stands in for the other process (it accepts, so a bare connect
    # check would be fooled too). The helper must move to a fresh port.
    real = _free_port
    with closing(socket.socket()) as squatter:
        squatter.bind(("127.0.0.1", 0))
        squatter.listen()
        taken = int(squatter.getsockname()[1])
        picks = iter([taken, taken])
        monkeypatch.setattr(
            sys.modules[__name__], "_free_port", lambda: next(picks, None) or real()
        )
        with gunicorn_server(trusted=None) as port:
            assert port != taken
            status, body = _get(port, "127.0.0.1", {"X-Forwarded-For": "198.51.100.7"})
    assert status == 200
    assert body["limiter_key"] == "198.51.100.7"
