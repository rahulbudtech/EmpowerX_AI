"""Health / liveness / readiness endpoints (ops only — not product logic)."""

from __future__ import annotations

from fastapi import APIRouter, Response, status

from app.infrastructure.database import ping_database
from app.infrastructure.redis import ping_redis

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """
    Liveness + dependency probe.

    ``status`` is ``ok`` when Redis is up, ``degraded`` when Redis is down
    (API process itself is still alive). Celery wiring comes next.
    """
    redis_ok = ping_redis()
    return {
        "status": "ok" if redis_ok else "degraded",
        "redis": "ok" if redis_ok else "unavailable",
    }


@router.get("/ready")
def ready(response: Response) -> dict[str, str]:
    """
    Readiness probe for load balancers / orchestrators.

    200 only when both Postgres and Redis answer; otherwise 503 so traffic is
    not routed to an instance that cannot serve analyze/poll requests. Status
    per dependency only — no connection details are exposed.
    """
    database_ok = ping_database()
    redis_ok = ping_redis()
    is_ready = database_ok and redis_ok
    if not is_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return {
        "status": "ready" if is_ready else "not_ready",
        "database": "ok" if database_ok else "unavailable",
        "redis": "ok" if redis_ok else "unavailable",
    }
