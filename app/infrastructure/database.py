"""
Shared database wiring (engine + session factory).

Modality-specific tables/queries live in each module's models/repository.
"""

from __future__ import annotations

import logging
from collections.abc import Generator

from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Bound connection attempts so a down/unreachable DB fails fast (readiness probe,
# workers) instead of waiting on the OS TCP timeout.
_DB_CONNECT_TIMEOUT_S = 5


class Base(DeclarativeBase):
    """SQLAlchemy declarative base for all ORM models."""


def _build_engine():
    settings = get_settings()
    connect_args: dict[str, int] = {}
    if settings.database_url.startswith("postgresql"):
        connect_args["connect_timeout"] = _DB_CONNECT_TIMEOUT_S
    return create_engine(
        settings.database_url,
        pool_pre_ping=True,
        connect_args=connect_args,
    )


engine = _build_engine()
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, class_=Session)


def ping_database() -> bool:
    """Return True if Postgres answers ``SELECT 1``; False on any DB error."""
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        return True
    except SQLAlchemyError as exc:
        # Class name only: connection strings / hosts stay out of logs.
        logger.warning("Database ping failed: %s", type(exc).__name__)
        return False


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
