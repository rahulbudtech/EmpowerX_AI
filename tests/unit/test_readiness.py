"""Task 20 — /ready reports 200 only when Postgres and Redis both answer."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app.api.routes import health as health_routes
from app.infrastructure import database


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()
    app.include_router(health_routes.router)
    return TestClient(app)


def _set_deps(monkeypatch: pytest.MonkeyPatch, *, db: bool, redis: bool) -> None:
    monkeypatch.setattr(health_routes, "ping_database", lambda: db)
    monkeypatch.setattr(health_routes, "ping_redis", lambda: redis)


def test_ready_200_when_database_and_redis_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_deps(monkeypatch, db=True, redis=True)
    res = client.get("/ready")
    assert res.status_code == 200
    assert res.json() == {"status": "ready", "database": "ok", "redis": "ok"}


@pytest.mark.parametrize(
    ("db", "redis", "expected"),
    [
        (False, True, {"database": "unavailable", "redis": "ok"}),
        (True, False, {"database": "ok", "redis": "unavailable"}),
        (False, False, {"database": "unavailable", "redis": "unavailable"}),
    ],
)
def test_ready_503_when_any_dependency_down(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    db: bool,
    redis: bool,
    expected: dict[str, str],
) -> None:
    _set_deps(monkeypatch, db=db, redis=redis)
    res = client.get("/ready")
    assert res.status_code == 503
    assert res.json() == {"status": "not_ready", **expected}


def test_ready_requires_no_auth_and_exposes_no_details(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_deps(monkeypatch, db=False, redis=False)
    res = client.get("/ready")  # no headers on purpose
    assert set(res.json()) == {"status", "database", "redis"}


def test_health_stays_a_liveness_probe(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """/health keeps its existing contract (200 even with Redis down)."""
    _set_deps(monkeypatch, db=False, redis=False)
    res = client.get("/health")
    assert res.status_code == 200
    assert res.json() == {"status": "degraded", "redis": "unavailable"}


def test_ping_database_true_when_select_works(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[str] = []

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def execute(self, stmt):
            executed.append(str(stmt))

    monkeypatch.setattr(database, "engine", type("E", (), {"connect": lambda self: _Conn()})())
    assert database.ping_database() is True
    assert executed == ["SELECT 1"]


def test_ping_database_false_on_db_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Engine:
        def connect(self):
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(database, "engine", _Engine())
    assert database.ping_database() is False
