"""Task 01 — facility-scoped findings access."""

from __future__ import annotations

import time
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt
import pytest

from app.core.config import Settings
from app.modules.auth.service import (
    AuthError,
    require_analyze_access_token,
    require_findings_poll_access_token,
)
from app.modules.radiology.service import FindingNotFoundError, get_findings


def _cfg() -> Settings:
    return Settings(
        _env_file=None,
        app_env="local",
        jwt_access_secret="unit-test-jwt-secret-at-least-32-bytes",
        ai_service_key="unit-test-service-key-value",
        enable_openapi=False,
    )


def _token(*, token_type: str, facility_id: str | None) -> str:
    payload: dict[str, object] = {
        "sub": "user-1",
        "type": token_type,
        "exp": int(time.time()) + 600,
    }
    if facility_id is not None:
        payload["facilityId"] = facility_id
    return jwt.encode(payload, _cfg().jwt_access_secret, algorithm="HS256")


def test_findings_poll_requires_facility_jwt() -> None:
    cfg = _cfg()
    with pytest.raises(AuthError):
        require_findings_poll_access_token(None, settings=cfg)

    with pytest.raises(AuthError):
        require_findings_poll_access_token(
            _token(token_type="facility_access", facility_id=None),
            settings=cfg,
        )

    with pytest.raises(AuthError):
        require_findings_poll_access_token(
            _token(token_type="admin_access", facility_id="fac-a"),
            settings=cfg,
        )


def test_findings_poll_accepts_facility_scoped_jwt() -> None:
    claims = require_findings_poll_access_token(
        _token(token_type="technician_access", facility_id="fac-a"),
        settings=_cfg(),
    )
    assert claims.facility_id == "fac-a"


def test_analyze_still_requires_facility_id() -> None:
    with pytest.raises(AuthError):
        require_analyze_access_token(
            _token(token_type="facility_access", facility_id=""),
            settings=_cfg(),
        )


def test_get_findings_same_facility_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    finding_id = uuid.uuid4()
    now = datetime.now(timezone.utc)
    row = SimpleNamespace(
        id=finding_id,
        case_id="CS-1",
        facility_id="fac-a",
        source_file="a.dcm",
        modality="DX",
        status="completed",
        provider="gemini-3.6-flash",
        report=None,
        preprocess_image_url=None,
        error_message=None,
        processing_duration_seconds=12,
        created_at=now,
        updated_at=now,
    )
    monkeypatch.setattr(
        "app.modules.radiology.service.get_finding_by_id_for_facility",
        lambda db, fid, *, facility_id: row if facility_id == "fac-a" else None,
    )
    result = get_findings(MagicMock(), finding_id, facility_id="fac-a")
    assert result.id == finding_id
    assert result.case_id == "CS-1"


def test_get_findings_cross_facility_is_404(monkeypatch: pytest.MonkeyPatch) -> None:
    finding_id = uuid.uuid4()
    monkeypatch.setattr(
        "app.modules.radiology.service.get_finding_by_id_for_facility",
        lambda db, fid, *, facility_id: None,
    )
    with pytest.raises(FindingNotFoundError):
        get_findings(MagicMock(), finding_id, facility_id="fac-b")


def test_repository_facility_scope_denies_mismatch_and_legacy() -> None:
    from app.modules.radiology.repository import get_finding_by_id_for_facility

    finding_id = uuid.uuid4()
    owned = SimpleNamespace(id=finding_id, facility_id="fac-a")
    legacy = SimpleNamespace(id=finding_id, facility_id=None)
    db = MagicMock()

    # Patch inner lookup
    import app.modules.radiology.repository as repo

    original = repo.get_finding_by_id
    try:
        repo.get_finding_by_id = lambda _db, _fid: owned  # type: ignore[assignment]
        assert (
            get_finding_by_id_for_facility(db, finding_id, facility_id="fac-a") is owned
        )
        assert get_finding_by_id_for_facility(db, finding_id, facility_id="fac-b") is None

        repo.get_finding_by_id = lambda _db, _fid: legacy  # type: ignore[assignment]
        assert get_finding_by_id_for_facility(db, finding_id, facility_id="fac-a") is None
    finally:
        repo.get_finding_by_id = original  # type: ignore[assignment]
