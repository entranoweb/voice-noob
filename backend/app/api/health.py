"""Health check endpoints.

Provides standard and Kubernetes-style health probes:
- /health - Basic health check
- /health/db - Database connectivity (status only)
- /health/redis - Redis connectivity (status only)
- /health/ready - Kubernetes readiness probe
- /health/live - Kubernetes liveness probe
- /health/detailed - Full service status with metrics (METRICS_TOKEN required)
- /health/loop-lag - Event-loop lag percentiles (METRICS_TOKEN required)
"""

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.log_redaction import describe_exception
from app.db.redis import get_redis
from app.db.session import get_db
from app.monitoring import loop_lag
from app.monitoring.metrics import metrics_request_allowed
from app.services.call_registry import get_call_count, is_shutting_down
from app.services.drain import is_draining

logger = logging.getLogger(__name__)

router = APIRouter()


async def require_metrics_token(request: Request) -> None:
    """Gate an operator-only endpoint exactly as /metrics is gated.

    Same header, same rule (DEBUG, or METRICS_TOKEN as a bearer token; no token
    configured means nobody), and the same 404 so the endpoint does not
    advertise itself. The bodies carry the active-call count, the pid and the
    feature list.
    """
    if not metrics_request_allowed(request.headers.get("authorization")):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Basic health check endpoint."""
    return {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
    }


# These answer without a login. A failure body is a status and nothing else, not
# even the exception type; the detail (scrubbed) is in the log only, since a
# database error string holds the statement and its parameters and a Redis one
# holds the host.
@router.get("/health/db")
async def health_check_db(response: Response, db: AsyncSession = Depends(get_db)) -> dict[str, str]:
    """Database health check endpoint."""
    try:
        result = await db.execute(text("SELECT 1"))
        result.scalar()
        return {"status": "healthy", "database": "connected"}
    except Exception as e:
        logger.error("Database health check failed: %s", describe_exception(e))  # noqa: TRY400
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unhealthy", "database": "unavailable"}


@router.get("/health/redis")
async def health_check_redis(
    response: Response,
    redis: Any = Depends(get_redis),
) -> dict[str, str]:
    """Redis health check endpoint.

    Takes the client via Depends rather than calling get_redis() directly, so it
    matches the database check and honours dependency overrides. Calling the
    imported function directly bypassed every override, which is why this probe
    always reached for a real Redis under test.
    """
    try:
        await redis.ping()
        return {"status": "healthy", "redis": "connected"}
    except Exception as e:
        logger.error("Redis health check failed: %s", describe_exception(e))  # noqa: TRY400
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unhealthy", "redis": "unavailable"}


@router.get("/health/ready")
async def readiness_probe(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Kubernetes readiness probe.

    Returns 503 if:
    - Database is unavailable
    - Redis is unavailable
    - The worker is draining for a deploy (SIGTERM received, live calls finishing)
    - Shutdown is in progress
    """
    # Draining for a deploy: still alive and carrying calls, but send no more.
    if is_draining():
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": "draining"}

    # Check if shutdown is in progress
    if is_shutting_down():
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": "shutdown_in_progress"}

    # Check database
    try:
        result = await db.execute(text("SELECT 1"))
        result.scalar()
    except Exception as e:
        logger.warning("Readiness check failed: database: %s", describe_exception(e))
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": f"database unavailable ({type(e).__name__})"}

    # Check Redis
    try:
        redis = await get_redis()
        await redis.ping()
    except Exception as e:
        logger.warning("Readiness check failed: redis: %s", describe_exception(e))
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "not_ready", "reason": f"redis unavailable ({type(e).__name__})"}

    return {"status": "ready"}


@router.get("/health/live")
async def liveness_probe() -> dict[str, str]:
    """Kubernetes liveness probe.

    Returns 200 if the service is alive.
    This should be a simple, fast check that doesn't depend on external services.
    """
    return {"status": "alive"}


@router.get("/health/detailed", dependencies=[Depends(require_metrics_token)])
async def detailed_health(
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Detailed health check with call registry stats.

    Returns comprehensive status including:
    - Database status
    - Redis status
    - Active calls count
    - Shutdown status
    - Feature flags
    """
    result: dict[str, Any] = {
        "status": "healthy",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "services": {},
        "features": {
            "call_registry": settings.ENABLE_CALL_REGISTRY,
            "prometheus_metrics": settings.ENABLE_PROMETHEUS_METRICS,
            "connection_draining": settings.ENABLE_CONNECTION_DRAINING,
        },
    }

    # Check database
    try:
        db_result = await db.execute(text("SELECT 1"))
        db_result.scalar()
        result["services"]["database"] = "healthy"
    except Exception as e:
        logger.warning("Detailed health: database unhealthy: %s", describe_exception(e))
        result["services"]["database"] = f"unhealthy: database unavailable ({type(e).__name__})"
        result["status"] = "degraded"

    # Check Redis
    try:
        redis = await get_redis()
        await redis.ping()
        result["services"]["redis"] = "healthy"
    except Exception as e:
        logger.warning("Detailed health: redis unhealthy: %s", describe_exception(e))
        result["services"]["redis"] = f"unhealthy: redis unavailable ({type(e).__name__})"
        result["status"] = "degraded"

    # Call registry stats
    if settings.ENABLE_CALL_REGISTRY:
        try:
            call_count = await get_call_count()
            result["calls"] = {
                "active": call_count,
                "shutting_down": is_shutting_down(),
                "draining": is_draining(),
            }
        except Exception as e:
            logger.warning("Detailed health: call registry error: %s", describe_exception(e))
            result["calls"] = {"error": f"call registry unavailable ({type(e).__name__})"}

    if result["status"] != "healthy":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return result


@router.get("/health/loop-lag", dependencies=[Depends(require_metrics_token)])
async def health_loop_lag() -> dict[str, float | int | bool]:
    """Event-loop lag percentiles for the one worker process that answered.

    Needs the /metrics bearer token (METRICS_TOKEN); 404 without it.

    With several workers each request lands on any of them; ``pid`` in the
    response says which. Compare pids over repeated requests, not one reading.

    Use p95 to size concurrent calls per process: ramp load and find the knee
    where p95 starts climbing. See app/monitoring/loop_lag.py for why this beats
    CPU% and turn latency as a saturation signal.
    """
    return loop_lag.snapshot()
