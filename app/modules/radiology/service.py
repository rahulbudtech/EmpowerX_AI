"""
Radiology orchestration: enqueue (API) + process (Celery worker).

API stays thin: validate → stage file → DB queued row → Celery delay.
Worker calls ``process_queued_dicom`` for preprocess → LLM → DB update.
Token usage is recorded best-effort and never fails the analyze job.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.modules.radiology.admission import assert_analyze_admitted
from app.modules.radiology.exposure_quality import fuse_exposure_quality
from app.modules.radiology.llm import (
    FindingsLLMError,
    FindingsLLMTransientError,
    derive_view_position,
    generate_findings_report,
)
from app.modules.radiology.preprocess import (
    DicomPreprocessError,
    PreprocessResult,
    collect_missing_dicom_fields,
    preprocess_dicom_bytes,
    preprocess_dicom_path,
)
from app.modules.radiology.llm_settings import (
    LlmSettingsValidationError,
    ResolvedLlmSelection,
    resolve_llm_selection,
    to_settings_response,
    validate_settings_update,
)
from app.modules.radiology.models import FindingsStatus
from app.modules.radiology.repository import (
    accumulate_token_usage,
    create_queued_finding,
    get_finding_by_id,
    get_finding_by_id_for_facility,
    mark_finding_completed,
    mark_finding_failed,
    mark_finding_processing,
    upsert_llm_settings,
)
from app.modules.radiology.schemas import (
    DicomAnalyzeBatchQueuedResponse,
    DicomAnalyzeQueuedResponse,
    FindingsDetailResponse,
    LlmSettingsResponse,
    LlmSettingsUpdateRequest,
    LlmTokenUsage,
    RadiologyReport,
    SafeDicomMetadata,
    ViewPosition,
)
from app.modules.radiology.storage import save_preprocessed_image, save_upload_bytes
from app.modules.radiology.token_cost import estimate_cost_usd
from app.modules.radiology.upload_validation import (
    ALLOWED_DICOM_EXTENSIONS,
    is_allowed_dicom_filename,
    looks_like_dicom_bytes,
)

logger = logging.getLogger(__name__)


class RadiologyServiceError(Exception):
    """Domain error for the radiology analyze pipeline."""


class InvalidUploadError(RadiologyServiceError):
    """Client upload is missing or empty / over limits (maps to HTTP 400)."""


class InvalidLlmSettingsError(RadiologyServiceError):
    """LLM settings body failed validation (maps to HTTP 400)."""


class FindingNotFoundError(RadiologyServiceError):
    """No findings row for the given id (maps to HTTP 404)."""


class PermanentPipelineError(RadiologyServiceError):
    """Bad data / config — do not Celery-retry; mark finding failed."""

    def __init__(
        self,
        message: str,
        *,
        token_usage: LlmTokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.token_usage = token_usage


class TransientPipelineError(RadiologyServiceError):
    """Flaky infra / LLM — Celery may retry; keep finding as processing."""

    def __init__(
        self,
        message: str,
        *,
        token_usage: LlmTokenUsage | None = None,
    ) -> None:
        super().__init__(message)
        self.token_usage = token_usage


@dataclass(slots=True)
class AnalyzeResult:
    """In-memory analyze output (scripts / unit tests)."""

    report: RadiologyReport
    metadata: SafeDicomMetadata
    preprocess: PreprocessResult
    provider: str
    usage: LlmTokenUsage | None = None


@dataclass(slots=True)
class UploadFilePayload:
    """One uploaded DICOM already read into memory (route → service)."""

    data: bytes
    filename: str | None


def _validate_one_dicom_upload(item: UploadFilePayload, *, max_bytes: int) -> None:
    """Reject empty, oversized, wrong extension, or non-DICOM content."""
    name = item.filename or "upload.dcm"

    if not item.data:
        raise InvalidUploadError(f"Empty file upload: {name}")
    if len(item.data) > max_bytes:
        raise InvalidUploadError(
            f"File too large: {name} "
            f"({len(item.data)} bytes). Maximum is {max_bytes // (1024 * 1024)} MB per DICOM."
        )
    if not is_allowed_dicom_filename(name):
        allowed = ", ".join(ALLOWED_DICOM_EXTENSIONS)
        raise InvalidUploadError(
            f"Unsupported file type: {name}. Only DICOM uploads are allowed ({allowed})."
        )
    if not looks_like_dicom_bytes(item.data):
        raise InvalidUploadError(
            f"File is not a valid DICOM: {name}. "
            "Expected a DICOM Part 10 file (.dcm / .dicom)."
        )


def _validate_upload_batch(
    files: list[UploadFilePayload],
    *,
    settings: Settings,
) -> None:
    max_files = settings.max_dicom_files_per_request
    max_bytes = settings.max_dicom_file_size_mb * 1024 * 1024

    if not files:
        raise InvalidUploadError("At least one DICOM file is required.")
    if len(files) > max_files:
        raise InvalidUploadError(
            f"Too many files: got {len(files)}, maximum is {max_files}."
        )

    for item in files:
        _validate_one_dicom_upload(item, max_bytes=max_bytes)


def _persist_token_usage_best_effort(
    db: Session,
    *,
    finding_id: uuid.UUID,
    usage: LlmTokenUsage | None,
    case_id: str | None,
    settings: Settings,
) -> None:
    """
    Upsert token usage; log and swallow failures so analyze is never blocked.
    """
    if usage is None:
        return
    try:
        cost = estimate_cost_usd(
            usage,
            settings.token_cost_rates_for_model(usage.llm_model),
        )
        accumulate_token_usage(
            db,
            finding_id=finding_id,
            usage=usage,
            estimated_cost_usd=cost,
            case_id=case_id,
        )
    except Exception:  # noqa: BLE001 — usage must not fail the job
        logger.exception(
            "Failed to persist radiology token usage finding_id=%s",
            finding_id,
        )


def _require_case_id(case_id: str | None) -> str:
    """Normalize frontend case_id; blank/whitespace is rejected."""
    value = (case_id or "").strip()
    if not value:
        raise InvalidUploadError("case_id is required.")
    return value


def _require_facility_id(facility_id: str | None) -> str:
    """Normalize JWT facilityId; blank is rejected (never take from Form/DICOM)."""
    value = (facility_id or "").strip()
    if not value:
        raise RadiologyServiceError("facility_id is required from the access token.")
    return value


def enqueue_dicom_analyze(
    data: bytes,
    *,
    db: Session,
    case_id: str,
    facility_id: str,
    filename: str | None = None,
    settings: Settings | None = None,
) -> DicomAnalyzeQueuedResponse:
    """
    Stage one DICOM, create ``queued`` row, push Celery task.

    Prefer ``enqueue_dicom_batch`` from the API (applies count/size limits +
    single-transaction batch admit). Scripts may call this for a single file.
    ``case_id`` must come from the frontend (never from DICOM).
    ``facility_id`` must come from the verified JWT (never from Form/DICOM).
    """
    return enqueue_dicom_batch(
        [UploadFilePayload(data=data, filename=filename)],
        db=db,
        case_id=case_id,
        facility_id=facility_id,
        settings=settings,
    ).jobs[0]


def enqueue_dicom_batch(
    files: list[UploadFilePayload],
    *,
    db: Session,
    case_id: str,
    facility_id: str,
    settings: Settings | None = None,
) -> DicomAnalyzeBatchQueuedResponse:
    """
    API entry: validate → admit → stage files → one DB commit → Celery delay.

    ``case_id`` is required from the frontend and applied to every job in the batch.
    ``facility_id`` is required from the JWT and applied to every job in the batch.

    No outbox: if Celery publish fails after commit, rows remain ``queued`` for
    operational recovery (Task 16 slim — validate + single transaction only).
    """
    cfg = settings or get_settings()
    normalized_case_id = _require_case_id(case_id)
    normalized_facility_id = _require_facility_id(facility_id)
    _validate_upload_batch(files, settings=cfg)

    # Tasks 06/07 — before any file write / DB / Celery side effects.
    assert_analyze_admitted(
        facility_id=normalized_facility_id,
        file_count=len(files),
        settings=cfg,
    )

    selection = resolve_llm_selection(db, settings=cfg)
    staged: list[tuple[uuid.UUID, Path, str]] = []
    for item in files:
        finding_id = uuid.uuid4()
        source_name = item.filename or "upload.dcm"
        file_path = save_upload_bytes(
            item.data,
            finding_id=finding_id,
            filename=source_name,
            settings=cfg,
        )
        staged.append((finding_id, file_path, source_name))

    # Task 16 — one transaction for all queued rows in the batch.
    rows: list[tuple[object, Path]] = []
    try:
        for finding_id, file_path, source_name in staged:
            row = create_queued_finding(
                db,
                finding_id=finding_id,
                provider=selection.primary_model,
                case_id=normalized_case_id,
                facility_id=normalized_facility_id,
                source_file=source_name,
                commit=False,
            )
            rows.append((row, file_path))
        db.commit()
        for row, _path in rows:
            db.refresh(row)
    except Exception:
        db.rollback()
        raise

    # Late import avoids circular import at module load (celery → tasks → service).
    from app.workers.tasks.radiology_tasks import analyze_dicom_task

    jobs: list[DicomAnalyzeQueuedResponse] = []
    for row, file_path in rows:
        analyze_dicom_task.delay(str(row.id), str(file_path))
        logger.info(
            "Enqueued radiology.analyze_dicom finding_id=%s",
            row.id,
        )
        jobs.append(
            DicomAnalyzeQueuedResponse(
                id=row.id,
                case_id=row.case_id,
                source_file=row.source_file,
                provider=row.provider,
                status=row.status,
            )
        )
    return DicomAnalyzeBatchQueuedResponse(jobs=jobs)


def process_queued_dicom(
    db: Session,
    *,
    finding_id: uuid.UUID,
    file_path: str | Path,
    settings: Settings | None = None,
) -> None:
    """
    Worker entry: preprocess → LLM → mark completed.

    Permanent errors → mark ``failed`` and raise ``PermanentPipelineError``.
    Transient errors → leave status ``processing`` and raise
    ``TransientPipelineError`` so Celery can retry (failed only after max retries).

    When the LLM ran, token usage is accumulated even if the job fails or retries.

    ``case_id`` is taken only from the findings row (set at enqueue from the
    frontend). It is never derived from DICOM metadata.
    """
    cfg = settings or get_settings()
    path = Path(file_path)

    row = mark_finding_processing(db, finding_id)
    if row is None:
        existing = get_finding_by_id(db, finding_id)
        if existing is not None and existing.status in (
            FindingsStatus.COMPLETED,
            FindingsStatus.FAILED,
        ):
            # Duplicate Celery delivery after terminal state — leave report alone.
            logger.info(
                "Skipping duplicate worker run finding_id=%s status=%s",
                finding_id,
                existing.status,
            )
            return
        raise FindingNotFoundError(f"Findings not found: {finding_id}")

    # Source of truth: frontend case_id stored on the finding at enqueue.
    job_case_id = row.case_id

    try:
        try:
            pre = preprocess_dicom_path(
                path,
                use_dicom_window=True,
                case_id=job_case_id,
            )
        except FileNotFoundError as exc:
            raise PermanentPipelineError(str(exc)) from exc
        except DicomPreprocessError as exc:
            raise PermanentPipelineError(str(exc)) from exc

        # Local PNG until S3 — same disk as worker/API via PREPROCESS_IMAGE_DIR.
        image_path = save_preprocessed_image(
            pre.image_u8,
            finding_id=finding_id,
            settings=cfg,
        )

        selection = resolve_llm_selection(db, settings=cfg)
        result = _run_findings(pre, settings=cfg, selection=selection)
        completed = mark_finding_completed(
            db,
            finding_id,
            report=result.report,
            modality=result.metadata.modality,
            source_file=result.metadata.source_file or row.source_file,
            preprocess_metadata=result.metadata.model_dump(mode="json"),
            preprocess_image_url=str(image_path),
            provider=result.provider,
        )
        if completed is None:
            logger.info(
                "Skipped complete write finding_id=%s (not processing / already terminal)",
                finding_id,
            )
            return
        _persist_token_usage_best_effort(
            db,
            finding_id=finding_id,
            usage=result.usage,
            case_id=job_case_id,
            settings=cfg,
        )
        logger.info(
            "Completed radiology analyze finding_id=%s",
            finding_id,
        )
    except TransientPipelineError as exc:
        logger.warning(
            "Transient radiology failure finding_id=%s (Celery may retry)",
            finding_id,
            exc_info=True,
        )
        _persist_token_usage_best_effort(
            db,
            finding_id=finding_id,
            usage=exc.token_usage,
            case_id=job_case_id,
            settings=cfg,
        )
        raise
    except PermanentPipelineError as exc:
        logger.exception("Permanent radiology failure finding_id=%s", finding_id)
        mark_finding_failed(db, finding_id, error_message=str(exc))
        _persist_token_usage_best_effort(
            db,
            finding_id=finding_id,
            usage=exc.token_usage,
            case_id=job_case_id,
            settings=cfg,
        )
        raise
    except FindingNotFoundError:
        raise
    except Exception as exc:
        # Unexpected worker/runtime blip — treat as transient; task marks failed if exhausted.
        logger.exception("Unexpected radiology error finding_id=%s", finding_id)
        raise TransientPipelineError(str(exc)) from exc


def get_findings(
    db: Session,
    finding_id: uuid.UUID,
    *,
    facility_id: str,
) -> FindingsDetailResponse:
    """
    Load a findings job for the API, scoped to the caller's facility.

    Wrong facility, missing row, or legacy unscoped row → FindingNotFoundError (404).
    """
    scoped_facility_id = (facility_id or "").strip()
    if not scoped_facility_id:
        raise FindingNotFoundError(f"Findings not found: {finding_id}")

    row = get_finding_by_id_for_facility(
        db,
        finding_id,
        facility_id=scoped_facility_id,
    )
    if row is None:
        raise FindingNotFoundError(f"Findings not found: {finding_id}")

    report = None
    if row.report is not None:
        report = RadiologyReport.model_validate(row.report)

    return FindingsDetailResponse(
        id=row.id,
        case_id=row.case_id,
        source_file=row.source_file,
        modality=row.modality,
        status=row.status,
        provider=row.provider,
        report=report,
        preprocess_image_url=row.preprocess_image_url,
        error_message=row.error_message,
        processing_duration_seconds=row.processing_duration_seconds,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def analyze_dicom_path(
    path: str | Path,
    *,
    use_dicom_window: bool = True,
    case_id: str | None = None,
    settings: Settings | None = None,
) -> AnalyzeResult:
    """Full pipeline from a DICOM path on disk (no DB write)."""
    cfg = settings or get_settings()
    try:
        pre = preprocess_dicom_path(
            path,
            use_dicom_window=use_dicom_window,
            case_id=case_id,
        )
    except FileNotFoundError as exc:
        raise PermanentPipelineError(str(exc)) from exc
    except DicomPreprocessError as exc:
        raise PermanentPipelineError(str(exc)) from exc

    return _run_findings(pre, settings=cfg, selection=None)


def analyze_dicom_bytes(
    data: bytes,
    *,
    source_name: str | None = None,
    use_dicom_window: bool = True,
    case_id: str | None = None,
    settings: Settings | None = None,
) -> AnalyzeResult:
    """Full pipeline from upload bytes (no DB write)."""
    cfg = settings or get_settings()
    try:
        pre = preprocess_dicom_bytes(
            data,
            source_name=source_name,
            use_dicom_window=use_dicom_window,
            case_id=case_id,
        )
    except DicomPreprocessError as exc:
        raise PermanentPipelineError(str(exc)) from exc

    return _run_findings(pre, settings=cfg, selection=None)


def get_llm_settings(
    db: Session,
    *,
    settings: Settings | None = None,
) -> LlmSettingsResponse:
    """Return current primary/fallback selection (DB if set, else env) + options."""
    cfg = settings or get_settings()
    selection = resolve_llm_selection(db, settings=cfg)
    return to_settings_response(selection)


def update_llm_settings(
    db: Session,
    body: LlmSettingsUpdateRequest,
    *,
    settings: Settings | None = None,
) -> LlmSettingsResponse:
    """Validate, persist singleton settings, return the updated view."""
    cfg = settings or get_settings()
    try:
        primary_provider, primary_model, fallback_provider, fallback_model = (
            validate_settings_update(body)
        )
    except LlmSettingsValidationError as exc:
        raise InvalidLlmSettingsError(str(exc)) from exc

    upsert_llm_settings(
        db,
        primary_provider=primary_provider,
        primary_model=primary_model,
        fallback_provider=fallback_provider,
        fallback_model=fallback_model,
    )
    selection = resolve_llm_selection(db, settings=cfg)
    return to_settings_response(selection)


def _run_findings(
    pre: PreprocessResult,
    *,
    settings: Settings,
    selection: ResolvedLlmSelection | None,
) -> AnalyzeResult:
    try:
        llm_result = generate_findings_report(
            pre.image_u8,
            pre.metadata,
            settings=settings,
            selection=selection,
        )
    except FindingsLLMTransientError as exc:
        raise TransientPipelineError(str(exc), token_usage=exc.usage) from exc
    except FindingsLLMError as exc:
        raise PermanentPipelineError(str(exc), token_usage=exc.usage) from exc

    # System-owned fields after LLM: missing DICOM keys + fused exposure quality.
    # view_position is forced from DICOM-derived value (model must not invent it).
    view = derive_view_position(pre.metadata)
    try:
        view_position = ViewPosition(view)
    except ValueError:
        view_position = ViewPosition.UNKNOWN

    fused_technical = fuse_exposure_quality(
        pre.metadata.preprocessing.exposure_assessment,
        llm_result.report.technical_metadata,
    ).model_copy(update={"view_position": view_position})

    report = llm_result.report.model_copy(
        update={
            "technical_metadata": fused_technical,
            "missing_dicom_fields": collect_missing_dicom_fields(pre.metadata),
        }
    )

    return AnalyzeResult(
        report=report,
        metadata=pre.metadata,
        preprocess=pre,
        # Concrete model that produced the report (primary or fallback).
        provider=llm_result.model,
        usage=llm_result.usage,
    )
