"""Prometheus metrics for call monitoring.

Provides counters, histograms, and gauges for tracking call metrics.
Feature-flagged via ENABLE_PROMETHEUS_METRICS.
"""

from __future__ import annotations

import hmac
import os
import re

import structlog
from fastapi import APIRouter, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    multiprocess,
)

from app.core.config import settings

logger = structlog.get_logger()

# Create custom registry to avoid conflicts
REGISTRY = CollectorRegistry(auto_describe=True)

# Several gunicorn workers each hold their own copy of every metric below. When
# PROMETHEUS_MULTIPROC_DIR is set (docker-compose.prod.yml does), prometheus_client
# keeps each process's values in files in that directory and /metrics adds them
# up (see render_metrics). Only metric types that mode supports may live here:
# Counter, Histogram, Gauge with an explicit multiprocess_mode. No Info or Enum,
# no Gauge.set_function, no custom collector registered on REGISTRY.
MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"

# Counters
CALLS_INITIATED = Counter(
    "synthiq_calls_initiated_total",
    "Total number of calls initiated",
    ["agent_id"],
    registry=REGISTRY,
)

CALLS_COMPLETED = Counter(
    "synthiq_calls_completed_total",
    "Total number of calls completed successfully",
    ["agent_id"],
    registry=REGISTRY,
)

CALLS_FAILED = Counter(
    "synthiq_calls_failed_total",
    "Total number of calls that failed",
    ["agent_id", "error_type"],
    registry=REGISTRY,
)

CALLS_REFUSED = Counter(
    "synthiq_calls_refused_total",
    "Calls turned away because the active-call cap was reached",
    ["provider", "stage"],
    registry=REGISTRY,
)

CARRIER_HANGUPS = Counter(
    "synthiq_carrier_hangups_total",
    "Requests to end a call at the carrier when our side ended it",
    ["provider", "result"],
    registry=REGISTRY,
)

REDIS_FAIL_CLOSED_REFUSALS = Counter(
    "synthiq_redis_fail_closed_refusals_total",
    "Requests refused because Redis could not back a security control",
    ["guard"],
    registry=REGISTRY,
)

CAMPAIGN_TERMINAL_STATUS_MISSING = Counter(
    "synthiq_campaign_terminal_status_missing_total",
    "Campaign calls closed by the sweeper because no terminal status ever arrived",
    registry=REGISTRY,
)

TOOL_EVENTS_DROPPED = Counter(
    "synthiq_tool_events_dropped_total",
    "Tool executions that could not be stored against their call record",
    registry=REGISTRY,
)

PROVIDER_ERRORS_IGNORED = Counter(
    "synthiq_realtime_provider_errors_ignored_total",
    "Realtime provider error events that did not end the call",
    ["error_code"],
    registry=REGISTRY,
)

PROVIDER_ERRORS_FATAL = Counter(
    "synthiq_realtime_provider_errors_fatal_total",
    "Realtime provider errors that ended the call, by error code",
    ["error_code"],
    registry=REGISTRY,
)

CALLS_CUT_BY_DRAIN = Counter(
    "synthiq_drain_calls_cut_total",
    "Live calls still running when the deploy drain ran out and shutdown closed them",
    registry=REGISTRY,
)

# Histograms
CALLS_DURATION = Histogram(
    "synthiq_call_duration_seconds",
    "Call duration in seconds",
    ["agent_id"],
    buckets=(5, 15, 30, 60, 120, 300, 600, 1800),
    registry=REGISTRY,
)

# Latency to OpenAI and to the caller's first words. Labels are fixed sets
# (see _provider_label, _tier_label), never ids.
REALTIME_CONNECT_SECONDS = Histogram(
    "synthiq_realtime_connect_seconds",
    "Time to open the OpenAI Realtime connection, retries and backoff included",
    ["provider", "tier", "outcome"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 3, 5, 10, 20),
    registry=REGISTRY,
)

REALTIME_FIRST_AUDIO_SECONDS = Histogram(
    "synthiq_realtime_first_audio_seconds",
    "Time from the carrier's stream start to the first assistant audio sent to it",
    ["provider", "tier"],
    buckets=(0.25, 0.5, 1, 2, 3, 5, 8, 12, 20, 30, 60),
    registry=REGISTRY,
)

# Gauges
ACTIVE_CALLS = Gauge(
    "synthiq_active_calls_current",
    "Current number of active calls",
    registry=REGISTRY,
    # Calls in flight across the live workers: sum them. "live" drops a worker's
    # share when it dies (its calls died with it) instead of counting them forever.
    multiprocess_mode="livesum",
)

DRAINING = Gauge(
    "synthiq_draining",
    "1 while a worker is draining on SIGTERM (new calls refused, live calls finishing)",
    registry=REGISTRY,
    multiprocess_mode="livemax",
)

DRAIN_ACTIVE_CALLS = Gauge(
    "synthiq_drain_active_calls",
    "Phone calls still live in the workers that are draining",
    registry=REGISTRY,
    multiprocess_mode="livesum",
)


def record_drain_state(*, draining: bool, active_calls: int) -> None:
    """Publish this worker's drain state (called every poll while draining)."""
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return
    DRAINING.set(1 if draining else 0)
    DRAIN_ACTIVE_CALLS.set(active_calls)


def record_calls_cut_by_drain(count: int) -> None:
    """Count calls the drain timeout left running for shutdown to close."""
    if settings.ENABLE_PROMETHEUS_METRICS and count > 0:
        CALLS_CUT_BY_DRAIN.inc(count)


def record_call_initiated(agent_id: str) -> None:
    """Record a call initiation event.

    Args:
        agent_id: Agent handling the call.
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    CALLS_INITIATED.labels(agent_id=agent_id).inc()
    ACTIVE_CALLS.inc()
    logger.debug("metric_call_initiated", agent_id=agent_id)


def record_call_completed(agent_id: str, duration_seconds: float) -> None:
    """Record a successful call completion.

    Args:
        agent_id: Agent that handled the call.
        duration_seconds: Call duration in seconds.
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    CALLS_COMPLETED.labels(agent_id=agent_id).inc()
    CALLS_DURATION.labels(agent_id=agent_id).observe(duration_seconds)
    ACTIVE_CALLS.dec()
    logger.debug(
        "metric_call_completed",
        agent_id=agent_id,
        duration=duration_seconds,
    )


def record_call_refused(provider: str, stage: str) -> None:
    """Count a call refused at the admission cap.

    Args:
        provider: ``telnyx`` or ``twilio``.
        stage: ``webhook`` (answered with a busy message), ``socket`` (media
            stream closed after the webhook let it through) or ``draining``
            (the worker is draining for a deploy: answered with a spoken refusal).
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    CALLS_REFUSED.labels(provider=provider, stage=stage).inc()


def record_carrier_hangup(provider: str, result: str) -> None:
    """Count an attempt to end a call at the carrier.

    Args:
        provider: ``telnyx``.
        result: ``ended``, ``already_ended`` or ``failed``.
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    CARRIER_HANGUPS.labels(provider=provider, result=result).inc()


def record_benign_provider_error(error_code: str) -> None:
    """Count a provider error event the call carried on through."""
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    PROVIDER_ERRORS_IGNORED.labels(error_code=error_code).inc()


# The only labels the fatal-error counter ever takes. A code from the provider
# that is not here is counted as ``other``; the raw code stays in the log.
FATAL_ERROR_LABELS = frozenset(
    {
        "rate_limit_exceeded",
        "insufficient_quota",
        "billing_hard_limit_reached",
        "billing_not_active",
        "server_error",
        "session_expired",
        "invalid_request_error",
        "invalid_api_key",
        "model_not_found",
        "handshake_timeout",
        "connect_error",
    }
)
_HANDSHAKE_STATUS = re.compile(r"^handshake_http_(\d)\d\d$")


def _fatal_error_label(error_code: str | None) -> str:
    if not error_code:
        return "other"
    if error_code in FATAL_ERROR_LABELS:
        return error_code
    match = _HANDSHAKE_STATUS.match(error_code)
    return f"handshake_{match.group(1)}xx" if match else "other"


def record_fatal_provider_error(error_code: str | None) -> None:
    """Count a provider error that ended the call (or refused the handshake).

    The code comes from the provider, so it is mapped to a fixed set of labels
    (``FATAL_ERROR_LABELS``, ``handshake_<class>xx``, else ``other``).
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    PROVIDER_ERRORS_FATAL.labels(error_code=_fatal_error_label(error_code)).inc()


_KNOWN_TIERS = frozenset({"budget", "balanced", "premium-mini", "premium"})
_KNOWN_PROVIDERS = frozenset({"openai", "azure", "telnyx", "twilio"})


def _tier_label(tier: object) -> str:
    return tier if isinstance(tier, str) and tier in _KNOWN_TIERS else "other"


def _provider_label(provider: object) -> str:
    return provider if isinstance(provider, str) and provider in _KNOWN_PROVIDERS else "other"


def record_realtime_connect(
    provider: object, tier: object, seconds: float, *, ok: bool = True
) -> None:
    """Observe how long opening the Realtime connection took, retries included.

    ``outcome`` is ``ok`` or ``failed``: a call that gave up after 20 s of
    retries is the slow case this exists to show. A refusal is also counted by
    code in ``record_fatal_provider_error``.
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    REALTIME_CONNECT_SECONDS.labels(
        provider=_provider_label(provider),
        tier=_tier_label(tier),
        outcome="ok" if ok else "failed",
    ).observe(seconds)


def record_first_audio(carrier: object, tier: object, seconds: float) -> None:
    """Observe carrier stream start (before the model connects) to first audio sent."""
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    REALTIME_FIRST_AUDIO_SECONDS.labels(
        provider=_provider_label(carrier), tier=_tier_label(tier)
    ).observe(seconds)


def record_call_failed(agent_id: str, error_type: str) -> None:
    """Record a failed call.

    Args:
        agent_id: Agent that handled the call.
        error_type: Type of error that occurred.
    """
    if not settings.ENABLE_PROMETHEUS_METRICS:
        return

    CALLS_FAILED.labels(agent_id=agent_id, error_type=error_type).inc()
    ACTIVE_CALLS.dec()
    logger.debug(
        "metric_call_failed",
        agent_id=agent_id,
        error_type=error_type,
    )


def record_redis_refusal(guard: str) -> None:
    """Count a request refused because Redis could not back ``guard``.

    ``guard`` is a fixed name (``webhook_replay``, ``embed_key``,
    ``embed_session``, ``rate_limit``, ``stream_token``), never user input.
    """
    if settings.ENABLE_PROMETHEUS_METRICS:
        REDIS_FAIL_CLOSED_REFUSALS.labels(guard=guard).inc()


def record_campaign_terminal_status_missing() -> None:
    """Count a campaign call whose terminal callback never arrived."""
    if settings.ENABLE_PROMETHEUS_METRICS:
        CAMPAIGN_TERMINAL_STATUS_MISSING.inc()


def render_metrics() -> bytes:
    """The text exposition for /metrics.

    With PROMETHEUS_MULTIPROC_DIR set, a fresh registry reads every worker's
    files and sums them. A new registry per scrape is what the client documents:
    the collector must not be added to the registry the metrics live in, or
    they would be exported twice. Without it, this process's REGISTRY.
    """
    if not os.environ.get(MULTIPROC_ENV):
        return generate_latest(REGISTRY)
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
    return generate_latest(registry)


def metrics_request_allowed(authorization: str | None) -> bool:
    """Whether a request may read the metrics.

    The series carry agent ids as labels and say how busy each customer is.
    In DEBUG anyone may read them. Otherwise the request must present
    METRICS_TOKEN as a bearer token, and with no token configured nobody may.
    """
    if settings.DEBUG:
        return True
    token = settings.METRICS_TOKEN
    if not token:
        return False
    presented = (authorization or "").removeprefix("Bearer ").strip()
    return hmac.compare_digest(presented.encode(), token.encode())


def get_metrics_router() -> APIRouter:
    """Get router with /metrics endpoint.

    Returns:
        FastAPI router with Prometheus metrics endpoint.
    """
    router = APIRouter()

    @router.get("/metrics")
    async def metrics(request: Request) -> Response:
        """Prometheus metrics endpoint."""
        if not settings.ENABLE_PROMETHEUS_METRICS:
            return Response(
                content="Prometheus metrics disabled",
                status_code=503,
            )

        if not metrics_request_allowed(request.headers.get("authorization")):
            # 404, not 401: outside DEBUG the endpoint does not advertise itself.
            return Response(status_code=404)

        return Response(
            content=render_metrics(),
            media_type=CONTENT_TYPE_LATEST,
        )

    return router


__all__ = [
    "ACTIVE_CALLS",
    "CALLS_COMPLETED",
    "CALLS_DURATION",
    "CALLS_FAILED",
    "CALLS_INITIATED",
    "get_metrics_router",
    "record_call_completed",
    "record_call_failed",
    "record_call_initiated",
    "record_redis_refusal",
]
