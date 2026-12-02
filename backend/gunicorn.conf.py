"""Gunicorn configuration for production deployment.

Run with: gunicorn -c gunicorn.conf.py app.main:app
"""

import multiprocessing
import os
from pathlib import Path

from app.core.config import gunicorn_graceful_timeout_s, settings
from app.core.proxy import SETTING_NAME, trusted_proxy_ips

# Server socket
bind = os.getenv("GUNICORN_BIND", "0.0.0.0:8000")
backlog = 2048


def _int_env(name: str, default: int, minimum: int) -> int:
    """An integer environment variable, empty meaning the default. A bad value
    stops the server at start with a message naming the variable."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number (got {raw!r})") from None
    if value < minimum:
        raise ValueError(f"{name} must be {minimum} or more (got {value})")
    return value


# Worker processes
# Rule of thumb: (2 x $num_cores) + 1 for I/O bound apps
# For voice agents, we use fewer workers since each handles async I/O well
workers = _int_env("GUNICORN_WORKERS", min(multiprocessing.cpu_count() * 2 + 1, 8), minimum=1)
# Same worker, but SIGTERM first drains live calls (app/core/drain_worker.py).
worker_class = "app.core.drain_worker.DrainingUvicornWorker"
worker_connections = 1000


# Recycle a worker after N requests. 0 (the default) never recycles: gunicorn
# treats max_requests = 0 as "automatic restarts disabled" and the jitter is not
# read. A recycle stops the worker's server, which closes every live call it
# carries (a phone call is one long request), so it is off unless an operator
# trades that for a leak workaround. The jitter spreads recycles when it is on.
max_requests = _int_env("GUNICORN_MAX_REQUESTS", 0, minimum=0)
max_requests_jitter = _int_env("GUNICORN_MAX_REQUESTS_JITTER", 1000, minimum=0)

# Timeout configuration
timeout = 120  # Longer timeout for voice WebSocket connections
# Time a worker has to finish on SIGTERM, then it is killed. It covers, in order,
# the call drain (CALL_DRAIN_TIMEOUT_S: new calls refused, live calls left to
# finish), then each live call's tool grace and database writes (CALL_TOOL_GRACE_S,
# 10 s plus a few) and the registry drain (SHUTDOWN_DRAIN_TIMEOUT, 15 s). Settings
# refuses a CALL_TOOL_GRACE_S / SHUTDOWN_DRAIN_TIMEOUT pair that does not fit in
# the 40 s after the drain, and a drain above CALL_DRAIN_TIMEOUT_MAX_S
# (app/core/config.py). The container's stop_grace_period in
# docker-compose.prod.yml must exceed the largest value this can take.
graceful_timeout = gunicorn_graceful_timeout_s(settings.CALL_DRAIN_TIMEOUT_S)
keepalive = 5  # Keep connections alive for reuse

# Reverse proxy. Which peers may say who the real client is (X-Forwarded-For),
# handed by UvicornWorker to uvicorn's ProxyHeadersMiddleware. The limiter and
# the audit trail read the address that results. Loopback only unless
# TRUSTED_PROXY_IPS names the proxy; see app/core/proxy.py. gunicorn's own
# FORWARDED_ALLOW_IPS environment variable is deliberately not read.
forwarded_allow_ips = trusted_proxy_ips(os.getenv(SETTING_NAME))

# Process naming
proc_name = "synthiq-voice-api"

# Logging
accesslog = "-"  # stdout
errorlog = "-"  # stderr
loglevel = os.getenv("GUNICORN_LOG_LEVEL", "info")
access_log_format = '%(h)s %(l)s %(u)s %(t)s "%(r)s" %(s)s %(b)s "%(f)s" "%(a)s" %(D)s'

# Server mechanics
daemon = False
pidfile = None
umask = 0
user = None
group = None
tmp_upload_dir = None

# SSL configuration: set via environment variables GUNICORN_KEYFILE and GUNICORN_CERTFILE
keyfile = os.getenv("GUNICORN_KEYFILE")
certfile = os.getenv("GUNICORN_CERTFILE")


# Hooks for monitoring
def on_starting(server):
    """Called just before the master process is initialized.

    Metrics files of a previous run would be summed into this one's counters,
    so the master empties the multiprocess directory once, before any worker
    exists. The variable itself is set by the container, not here: workers must
    inherit it before they import prometheus_client.
    """
    directory = os.getenv("PROMETHEUS_MULTIPROC_DIR")
    if not directory:
        return
    path = Path(directory)
    path.mkdir(parents=True, exist_ok=True)
    for entry in path.iterdir():
        if entry.is_file():
            entry.unlink()


def on_reload(server):
    """Called to recycle workers during a reload via SIGHUP."""


def when_ready(server):
    """Called just after the server is started."""


def pre_fork(server, worker):
    """Called just before a worker is forked."""


def post_fork(server, worker):
    """Called just after a worker has been forked.

    Tells the app how many workers there are (gunicorn's own resolved number,
    including the default), which the admission cap multiplies by.
    """
    os.environ["WEB_CONCURRENCY"] = str(server.num_workers)


def post_worker_init(worker):
    """Called just after a worker has initialized the application."""


def worker_int(worker):
    """Called when a worker receives SIGINT or SIGQUIT."""


def worker_abort(worker):
    """Called when a worker receives SIGABRT."""


def pre_exec(server):
    """Called just before a new master process is forked."""


def child_exit(server, worker):
    """Called when a worker exits.

    Drops the dead worker's "live" gauge files (the active-calls count) so the
    gauge stops counting calls that died with it. Counters and histograms stay.
    """
    if os.getenv("PROMETHEUS_MULTIPROC_DIR"):
        from prometheus_client import multiprocess

        multiprocess.mark_process_dead(worker.pid)


def worker_exit(server, worker):
    """Called just after a worker has been exited."""


def nworkers_changed(server, new_value, old_value):
    """Called when the number of workers changes."""
