"""
Radiology persistence — DB read/write only (no LLM / preprocess).

Reusable from API service and Celery workers.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.modules.radiology.models import (
    FindingsStatus,
    RadiologyFinding,
    RadiologyLlmSettings,
    RadiologyTokenUsage,
)
from app.modules.radiology.schemas import LlmTokenUsage, RadiologyReport

_TERMINAL_STATUSES = frozenset(
    {
        FindingsStatus.COMPLETED,
        FindingsStatus.FAILED,
    }
)


def _as_int(value: int | None) -> int:
    return int(value or 0)


def _as_money(value: Decimal | None) -> Decimal:
    if value is None:
        return Decimal("0")
    return Decimal(value)


def _elapsed_seconds_since(started_at: datetime) -> int:
    """
    Wall-clock seconds from ``started_at`` to now (UTC), rounded.

    Used for end-to-end job time: enqueue (created_at) → completed/failed.
    """
    end = datetime.now(timezone.utc)
    start = started_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    return max(0, int(round((end - start).total_seconds())))


def create_queued_finding(
    db: Session,
    *,
    finding_id: uuid.UUID,
    provider: str,
    case_id: str | None = None,
    facility_id: str | None = None,
    source_file: str | None = None,
    commit: bool = True,
) -> RadiologyFinding:
    """
    Insert a job row in ``queued`` state (report null until worker finishes).

    When ``commit=False``, the caller must commit (batch enqueue uses one
    transaction for all files in the request).
    """
    row = RadiologyFinding(
        id=finding_id,
        case_id=case_id,
        facility_id=facility_id,
        source_file=source_file,
        modality=None,
        status=FindingsStatus.QUEUED,
        provider=provider,
        report=None,
        error_message=None,
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row


def mark_finding_processing(db: Session, finding_id: uuid.UUID) -> RadiologyFinding | None:
    """
    Atomically claim ``queued`` → ``processing``.

    - Claimed from queued → return processing row.
    - Already ``processing`` → return row (Celery retry; concurrency is 1).
    - Missing or already terminal (``completed`` / ``failed``) → ``None``
      (caller must no-op; never rewrite a terminal report).
    """
    claimed = db.execute(
        update(RadiologyFinding)
        .where(
            RadiologyFinding.id == finding_id,
            RadiologyFinding.status == FindingsStatus.QUEUED,
        )
        .values(
            status=FindingsStatus.PROCESSING,
            error_message=None,
            updated_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    if claimed.rowcount == 1:
        return get_finding_by_id(db, finding_id)

    row = get_finding_by_id(db, finding_id)
    if row is None:
        return None
    if row.status == FindingsStatus.PROCESSING:
        return row
    return None


def mark_finding_completed(
    db: Session,
    finding_id: uuid.UUID,
    *,
    report: RadiologyReport,
    modality: str | None = None,
    case_id: str | None = None,
    source_file: str | None = None,
    preprocess_metadata: dict | None = None,
    preprocess_image_url: str | None = None,
    provider: str | None = None,
) -> RadiologyFinding | None:
    """
    Persist report only when status is still ``processing``.

    Duplicate delivery after success is a no-op (does not overwrite report /
    ``edited_report``). Returns ``None`` when the row was not updated.
    """
    row = get_finding_by_id(db, finding_id)
    if row is None:
        return None
    if row.status != FindingsStatus.PROCESSING:
        return None

    values: dict = {
        "status": FindingsStatus.COMPLETED,
        "report": report.to_storage_dict(),
        "error_message": None,
        "processing_duration_seconds": _elapsed_seconds_since(row.created_at),
        "updated_at": datetime.now(timezone.utc),
    }
    if modality is not None:
        values["modality"] = modality
    if case_id is not None:
        values["case_id"] = case_id
    if source_file is not None:
        values["source_file"] = source_file
    if preprocess_metadata is not None:
        values["preprocess_metadata"] = preprocess_metadata
    if preprocess_image_url is not None:
        values["preprocess_image_url"] = preprocess_image_url
    if provider is not None:
        values["provider"] = provider[:64]

    result = db.execute(
        update(RadiologyFinding)
        .where(
            RadiologyFinding.id == finding_id,
            RadiologyFinding.status == FindingsStatus.PROCESSING,
        )
        .values(**values)
    )
    db.commit()
    if result.rowcount != 1:
        return None
    return get_finding_by_id(db, finding_id)


def mark_finding_failed(
    db: Session,
    finding_id: uuid.UUID,
    *,
    error_message: str,
) -> RadiologyFinding | None:
    """
    Mark failed only from ``queued`` / ``processing``.

    Never overwrites an already ``completed`` report.
    """
    row = get_finding_by_id(db, finding_id)
    if row is None:
        return None
    if row.status in _TERMINAL_STATUSES:
        return None

    result = db.execute(
        update(RadiologyFinding)
        .where(
            RadiologyFinding.id == finding_id,
            RadiologyFinding.status.in_(
                (FindingsStatus.QUEUED, FindingsStatus.PROCESSING)
            ),
        )
        .values(
            status=FindingsStatus.FAILED,
            error_message=error_message[:4000],
            processing_duration_seconds=_elapsed_seconds_since(row.created_at),
            updated_at=datetime.now(timezone.utc),
        )
    )
    db.commit()
    if result.rowcount != 1:
        return None
    return get_finding_by_id(db, finding_id)


def save_completed_finding(
    db: Session,
    *,
    report: RadiologyReport,
    provider: str,
    case_id: str | None = None,
    source_file: str | None = None,
    modality: str | None = None,
) -> RadiologyFinding:
    """Insert an already-completed findings row (sync / scripts)."""
    row = RadiologyFinding(
        case_id=case_id,
        source_file=source_file,
        modality=modality,
        status=FindingsStatus.COMPLETED,
        provider=provider,
        report=report.to_storage_dict(),
        error_message=None,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def get_finding_by_id(db: Session, finding_id: uuid.UUID) -> RadiologyFinding | None:
    """Fetch one findings row by primary key."""
    return db.get(RadiologyFinding, finding_id)


def get_finding_by_id_for_facility(
    db: Session,
    finding_id: uuid.UUID,
    *,
    facility_id: str,
) -> RadiologyFinding | None:
    """
    Fetch one findings row scoped to a facility.

    Missing row, legacy unscoped row (null facility_id), or facility mismatch
    all return ``None`` (API maps to non-enumerating 404).
    """
    row = get_finding_by_id(db, finding_id)
    if row is None:
        return None
    if not row.facility_id or row.facility_id != facility_id:
        return None
    return row


def get_token_usage_by_finding_id(
    db: Session,
    finding_id: uuid.UUID,
) -> RadiologyTokenUsage | None:
    """Fetch token usage row for a finding (at most one)."""
    return db.execute(
        select(RadiologyTokenUsage).where(RadiologyTokenUsage.finding_id == finding_id)
    ).scalar_one_or_none()


def accumulate_token_usage(
    db: Session,
    *,
    finding_id: uuid.UUID,
    usage: LlmTokenUsage,
    estimated_cost_usd: Decimal,
    case_id: str | None = None,
    llm_calls_delta: int = 1,
) -> RadiologyTokenUsage:
    """
    Insert or accumulate token usage for a finding job.

    Retries add to counters so spent tokens are not lost when Celery retries.
    """
    row = get_token_usage_by_finding_id(db, finding_id)
    cost_delta = Decimal(estimated_cost_usd)

    if row is None:
        row = RadiologyTokenUsage(
            finding_id=finding_id,
            case_id=case_id,
            llm_model=usage.llm_model,
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
            reasoning_tokens=usage.reasoning_tokens,
            cached_input_tokens=usage.cached_input_tokens,
            total_tokens=usage.total_tokens,
            llm_calls=max(0, llm_calls_delta),
            estimated_cost_usd=cost_delta,
        )
        db.add(row)
    else:
        if case_id is not None:
            row.case_id = case_id
        if usage.llm_model:
            row.llm_model = usage.llm_model
        row.input_tokens = _as_int(row.input_tokens) + usage.input_tokens
        row.output_tokens = _as_int(row.output_tokens) + usage.output_tokens
        row.reasoning_tokens = _as_int(row.reasoning_tokens) + usage.reasoning_tokens
        row.cached_input_tokens = (
            _as_int(row.cached_input_tokens) + usage.cached_input_tokens
        )
        row.total_tokens = _as_int(row.total_tokens) + usage.total_tokens
        row.llm_calls = _as_int(row.llm_calls) + max(0, llm_calls_delta)
        row.estimated_cost_usd = _as_money(row.estimated_cost_usd) + cost_delta

    db.commit()
    db.refresh(row)
    return row


def get_llm_settings_row(db: Session) -> RadiologyLlmSettings | None:
    """Return the singleton LLM settings row if one exists."""
    return db.execute(select(RadiologyLlmSettings).limit(1)).scalar_one_or_none()


def upsert_llm_settings(
    db: Session,
    *,
    primary_provider: str,
    primary_model: str,
    fallback_provider: str | None,
    fallback_model: str | None,
) -> RadiologyLlmSettings:
    """
    Create or update the singleton LLM settings row.

    At most one row is kept; subsequent saves overwrite that row.
    """
    row = get_llm_settings_row(db)
    if row is None:
        row = RadiologyLlmSettings(
            primary_provider=primary_provider,
            primary_model=primary_model,
            fallback_provider=fallback_provider,
            fallback_model=fallback_model,
        )
        db.add(row)
    else:
        row.primary_provider = primary_provider
        row.primary_model = primary_model
        row.fallback_provider = fallback_provider
        row.fallback_model = fallback_model

    db.commit()
    db.refresh(row)
    return row
