"""Tasks 06/07 — analyze rate limit and queue/disk backpressure."""

from __future__ import annotations

from pathlib import Path
import uuid
from unittest.mock import MagicMock

import pytest

from app.core.config import Settings
from app.modules.radiology.admission import (
    CapacityExceededError,
    RateLimitExceededError,
    assert_analyze_admitted,
    check_queue_and_disk_capacity,
    consume_analyze_rate_limit,
)
from app.modules.radiology.repository import create_queued_finding


def _cfg(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "app_env": "local",
        "enable_openapi": False,
        "analyze_rate_limit_per_facility": 5,
        "analyze_rate_limit_window_seconds": 3600,
        "radiology_queue_max_depth": 10,
        "radiology_min_free_disk_mb": 1,
        "radiology_celery_queue_name": "radiology",
        "upload_dir": "uploads",
    }
    base.update(overrides)
    return Settings(_env_file=None, **base)  # type: ignore[arg-type]


class _FakeRedis:
    """Minimal Redis stand-in for Lua rate-limit + LLEN."""

    def __init__(self, *, llen_value: int = 0, eval_result: list[int] | None = None) -> None:
        self.llen_value = llen_value
        self.eval_result = eval_result if eval_result is not None else [1, 3600]
        self.eval_calls: list[tuple] = []
        self.llen_calls: list[str] = []

    def eval(self, script: str, numkeys: int, key: str, *args: object) -> list[int]:
        self.eval_calls.append((key, args))
        assert key.startswith("rl:analyze:")
        assert "AI_SERVICE_KEY" not in key
        return list(self.eval_result)

    def llen(self, name: str) -> int:
        self.llen_calls.append(name)
        return self.llen_value


def test_rate_limit_allows_under_quota() -> None:
    client = _FakeRedis(eval_result=[1, 100])
    consume_analyze_rate_limit(
        facility_id="fac-a",
        file_count=2,
        settings=_cfg(),
        client=client,  # type: ignore[arg-type]
    )
    assert client.eval_calls
    key, args = client.eval_calls[0]
    assert key == "rl:analyze:fac-a"
    assert args[0] == 2


def test_rate_limit_rejects_over_quota() -> None:
    client = _FakeRedis(eval_result=[0, 42])
    with pytest.raises(RateLimitExceededError) as exc_info:
        consume_analyze_rate_limit(
            facility_id="fac-b",
            file_count=1,
            settings=_cfg(),
            client=client,  # type: ignore[arg-type]
        )
    assert exc_info.value.retry_after == 42


def test_rate_limit_key_never_uses_raw_api_key() -> None:
    client = _FakeRedis(eval_result=[1, 10])
    consume_analyze_rate_limit(
        facility_id="fac/../evil key!!",
        file_count=1,
        settings=_cfg(),
        client=client,  # type: ignore[arg-type]
    )
    key = client.eval_calls[0][0]
    assert " " not in key
    assert "evil" in key or key.startswith("rl:analyze:")
    assert "AI_SERVICE" not in key


def test_queue_depth_rejects_when_full(tmp_path: Path) -> None:
    cfg = _cfg(upload_dir=str(tmp_path), radiology_queue_max_depth=3)
    broker = _FakeRedis(llen_value=3)
    with pytest.raises(CapacityExceededError):
        check_queue_and_disk_capacity(
            settings=cfg,
            broker_client=broker,  # type: ignore[arg-type]
        )


def test_queue_depth_allows_when_under_limit(tmp_path: Path) -> None:
    cfg = _cfg(upload_dir=str(tmp_path), radiology_queue_max_depth=10)
    broker = _FakeRedis(llen_value=2)
    check_queue_and_disk_capacity(
        settings=cfg,
        broker_client=broker,  # type: ignore[arg-type]
    )
    assert broker.llen_calls == ["radiology"]


def test_disk_check_rejects_when_min_free_impossibly_high(tmp_path: Path) -> None:
    # 10**12 MB is larger than any real free disk → capacity error.
    cfg = _cfg(
        upload_dir=str(tmp_path),
        radiology_queue_max_depth=0,
        radiology_min_free_disk_mb=10**12,
    )
    with pytest.raises(CapacityExceededError):
        check_queue_and_disk_capacity(settings=cfg, broker_client=_FakeRedis())  # type: ignore[arg-type]


def test_assert_analyze_admitted_runs_both_checks(tmp_path: Path) -> None:
    cfg = _cfg(upload_dir=str(tmp_path), radiology_queue_max_depth=50)
    rate = _FakeRedis(eval_result=[1, 9])
    broker = _FakeRedis(llen_value=1)
    assert_analyze_admitted(
        facility_id="fac-a",
        file_count=3,
        settings=cfg,
        rate_limit_client=rate,  # type: ignore[arg-type]
        broker_client=broker,  # type: ignore[arg-type]
    )
    assert rate.eval_calls
    assert broker.llen_calls


def test_create_queued_finding_commit_false_flushes_without_commit() -> None:
    mock_db = MagicMock()
    row = create_queued_finding(
        mock_db,
        finding_id=uuid.uuid4(),
        provider="gemini-3.6-flash",
        case_id="CS-1",
        facility_id="fac-a",
        source_file="a.dcm",
        commit=False,
    )
    mock_db.add.assert_called_once()
    mock_db.flush.assert_called_once()
    mock_db.commit.assert_not_called()
    assert row.case_id == "CS-1"
    assert row.facility_id == "fac-a"
