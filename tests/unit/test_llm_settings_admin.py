"""Task 25 — LLM settings PUT is admin_access only."""

from __future__ import annotations

import time

import jwt
import pytest

from app.core.config import Settings
from app.modules.auth.service import (
    AuthError,
    require_llm_settings_read_token,
    require_llm_settings_write_token,
)


def _cfg() -> Settings:
    return Settings(
        _env_file=None,
        app_env="local",
        jwt_access_secret="unit-test-jwt-secret-at-least-32-bytes",
        ai_service_key="unit-test-service-key-value",
        enable_openapi=False,
    )


def _token(*, token_type: str, facility_id: str | None = "fac-a") -> str:
    payload: dict[str, object] = {
        "sub": "admin-1" if token_type == "admin_access" else "user-1",
        "type": token_type,
        "email": "someone@example.com",
        "exp": int(time.time()) + 600,
    }
    if facility_id is not None and token_type != "admin_access":
        payload["facilityId"] = facility_id
    return jwt.encode(payload, _cfg().jwt_access_secret, algorithm="HS256")


def test_llm_put_rejects_technician_and_facility() -> None:
    cfg = _cfg()
    with pytest.raises(AuthError):
        require_llm_settings_write_token(
            _token(token_type="technician_access"),
            settings=cfg,
        )
    with pytest.raises(AuthError):
        require_llm_settings_write_token(
            _token(token_type="facility_access"),
            settings=cfg,
        )


def test_llm_put_accepts_admin_access() -> None:
    claims = require_llm_settings_write_token(
        _token(token_type="admin_access", facility_id=None),
        settings=_cfg(),
    )
    assert claims.type == "admin_access"
    assert claims.user_id == "admin-1"


def test_llm_get_allows_technician_facility_and_admin() -> None:
    cfg = _cfg()
    for token_type in ("technician_access", "facility_access", "admin_access"):
        facility = None if token_type == "admin_access" else "fac-a"
        claims = require_llm_settings_read_token(
            _token(token_type=token_type, facility_id=facility),
            settings=cfg,
        )
        assert claims.type == token_type
