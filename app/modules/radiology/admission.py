"""
Analyze admission controls: per-facility rate limit + queue/disk backpressure.

Slim implementation (no reservation ledger / outbox). Redis keys never include
raw API keys — only a sanitized facility id.
"""

from __future__ import annotations

import logging
import re
import shutil
from pathlib import Path

import redis
from redis import Redis

from app.core.config import Settings, get_settings
from app.infrastructure.redis import get_redis_client

logger = logging.getLogger(__name__)

# Atomic consume-or-reject for analyze quota.
_RATE_LIMIT_LUA = """
local n = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local current = redis.call('INCRBY', KEYS[1], n)
if current == n then
  redis.call('EXPIRE', KEYS[1], window)
end
if current > limit then
  redis.call('DECRBY', KEYS[1], n)
  local ttl = redis.call('TTL', KEYS[1])
  if ttl < 0 then ttl = window end
  return {0, ttl}
end
local ttl = redis.call('TTL', KEYS[1])
if ttl < 0 then
  redis.call('EXPIRE', KEYS[1], window)
  ttl = window
end
return {1, ttl}
"""


class AdmissionError(Exception):
    """Base admission rejection (mapped to 429 / 503 by the route)."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


class RateLimitExceededError(AdmissionError):
    """Facility analyze quota exceeded (HTTP 429)."""

    def __init__(self, message: str, *, retry_after: int) -> None:
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class CapacityExceededError(AdmissionError):
    """Queue depth / disk / Redis admission unavailable (HTTP 503)."""


def _sanitize_facility_key(facility_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\-]", "_", (facility_id or "").strip())
    return (cleaned[:128] or "unknown")


def _broker_redis(settings: Settings) -> Redis:
    """Redis client aimed at the Celery broker (for queue LLEN)."""
    return redis.Redis.from_url(
        settings.resolved_celery_broker_url,
        decode_responses=True,
        protocol=2,
        socket_connect_timeout=2.0,
        socket_timeout=2.0,
    )


def consume_analyze_rate_limit(
    *,
    facility_id: str,
    file_count: int,
    settings: Settings | None = None,
    client: Redis | None = None,
) -> None:
    """
    Atomically consume ``file_count`` from the facility window quota.

    Raises ``RateLimitExceededError`` when over limit.
    Raises ``CapacityExceededError`` when Redis is unavailable (fail closed).
    No-op when limit is ``<= 0`` (disabled).
    """
    cfg = settings or get_settings()
    limit = int(cfg.analyze_rate_limit_per_facility)
    if limit <= 0:
        return

    n = max(1, int(file_count))
    window = max(1, int(cfg.analyze_rate_limit_window_seconds))
    key = f"rl:analyze:{_sanitize_facility_key(facility_id)}"
    r = client or get_redis_client()

    try:
        allowed, ttl = r.eval(_RATE_LIMIT_LUA, 1, key, n, window, limit)
    except redis.RedisError as exc:
        logger.warning("Analyze rate-limit Redis error: %s", exc)
        raise CapacityExceededError(
            "Analyze admission temporarily unavailable. Try again later."
        ) from exc

    if int(allowed) != 1:
        raise RateLimitExceededError(
            "Analyze rate limit exceeded for this facility. Try again later.",
            retry_after=int(ttl) if int(ttl) > 0 else window,
        )


def check_queue_and_disk_capacity(
    *,
    settings: Settings | None = None,
    broker_client: Redis | None = None,
) -> None:
    """
    Reject when radiology queue is too deep or free disk is too low.

    Raises ``CapacityExceededError``. Depth/disk checks with threshold ``0``
    are disabled. Redis errors on queue check fail closed.
    """
    cfg = settings or get_settings()

    max_depth = int(cfg.radiology_queue_max_depth)
    if max_depth > 0:
        queue_name = (cfg.radiology_celery_queue_name or "radiology").strip() or "radiology"
        try:
            r = broker_client or _broker_redis(cfg)
            depth = int(r.llen(queue_name) or 0)
        except redis.RedisError as exc:
            logger.warning("Radiology queue depth Redis error: %s", exc)
            raise CapacityExceededError(
                "Analyze admission temporarily unavailable. Try again later."
            ) from exc
        if depth >= max_depth:
            raise CapacityExceededError(
                "Radiology queue is at capacity. Try again later."
            )

    min_free_mb = int(cfg.radiology_min_free_disk_mb)
    if min_free_mb > 0:
        upload_root = Path(cfg.upload_dir)
        try:
            upload_root.mkdir(parents=True, exist_ok=True)
            free_bytes = shutil.disk_usage(upload_root).free
        except OSError as exc:
            logger.warning("Disk capacity check failed: %s", exc)
            raise CapacityExceededError(
                "Storage capacity check failed. Try again later."
            ) from exc
        free_mb = free_bytes // (1024 * 1024)
        if free_mb < min_free_mb:
            raise CapacityExceededError(
                "Insufficient disk space for new uploads. Try again later."
            )


def assert_analyze_admitted(
    *,
    facility_id: str,
    file_count: int,
    settings: Settings | None = None,
    rate_limit_client: Redis | None = None,
    broker_client: Redis | None = None,
) -> None:
    """Run rate-limit then queue/disk checks before staging / DB / Celery."""
    cfg = settings or get_settings()
    check_queue_and_disk_capacity(settings=cfg, broker_client=broker_client)
    consume_analyze_rate_limit(
        facility_id=facility_id,
        file_count=file_count,
        settings=cfg,
        client=rate_limit_client,
    )
