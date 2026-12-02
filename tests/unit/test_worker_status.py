"""Task 15 — conditional claim / complete; no overwrite of terminal reports."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.modules.radiology.models import FindingsStatus
from app.modules.radiology.repository import (
    mark_finding_completed,
    mark_finding_failed,
    mark_finding_processing,
)
from app.modules.radiology.schemas import (
    ExposureQuality,
    FindingItem,
    RadiologyReport,
    RecommendationItem,
    TechnicalMetadata,
    ViewPosition,
)
from app.modules.radiology.service import process_queued_dicom


def _report() -> RadiologyReport:
    return RadiologyReport(
        technical_metadata=TechnicalMetadata(
            view_position=ViewPosition.PA,
            exposure_quality=ExposureQuality.ADEQUATE,
            quality_notes="ok",
        ),
        findings=[FindingItem(observation="clear lungs")],
        recommendations=[RecommendationItem(modality="XR", rationale="none")],
        missing_dicom_fields=[],
    )


def test_mark_processing_claims_queued(monkeypatch: pytest.MonkeyPatch) -> None:
    finding_id = uuid.uuid4()
    claimed_row = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.PROCESSING,
        case_id="CS-1",
    )
    execute_result = SimpleNamespace(rowcount=1)
    db = MagicMock()
    db.execute.return_value = execute_result

    monkeypatch.setattr(
        "app.modules.radiology.repository.get_finding_by_id",
        lambda _db, _fid: claimed_row,
    )
    row = mark_finding_processing(db, finding_id)
    assert row is claimed_row
    db.execute.assert_called_once()
    db.commit.assert_called()


def test_mark_processing_allows_already_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding_id = uuid.uuid4()
    processing_row = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.PROCESSING,
        case_id="CS-1",
    )
    db = MagicMock()
    db.execute.return_value = SimpleNamespace(rowcount=0)
    monkeypatch.setattr(
        "app.modules.radiology.repository.get_finding_by_id",
        lambda _db, _fid: processing_row,
    )
    assert mark_finding_processing(db, finding_id) is processing_row


def test_mark_processing_rejects_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    finding_id = uuid.uuid4()
    completed = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.COMPLETED,
        report={"findings": []},
    )
    db = MagicMock()
    db.execute.return_value = SimpleNamespace(rowcount=0)
    monkeypatch.setattr(
        "app.modules.radiology.repository.get_finding_by_id",
        lambda _db, _fid: completed,
    )
    assert mark_finding_processing(db, finding_id) is None


def test_mark_completed_noops_when_not_processing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding_id = uuid.uuid4()
    original_report = {"keep": "me"}
    completed = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.COMPLETED,
        report=original_report,
        created_at=datetime.now(timezone.utc),
    )
    db = MagicMock()
    monkeypatch.setattr(
        "app.modules.radiology.repository.get_finding_by_id",
        lambda _db, _fid: completed,
    )
    result = mark_finding_completed(db, finding_id, report=_report())
    assert result is None
    db.execute.assert_not_called()
    assert completed.report is original_report


def test_mark_failed_does_not_overwrite_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding_id = uuid.uuid4()
    completed = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.COMPLETED,
        report={"ok": True},
        created_at=datetime.now(timezone.utc),
    )
    db = MagicMock()
    monkeypatch.setattr(
        "app.modules.radiology.repository.get_finding_by_id",
        lambda _db, _fid: completed,
    )
    assert mark_finding_failed(db, finding_id, error_message="boom") is None
    db.execute.assert_not_called()


def test_process_queued_dicom_noop_when_already_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding_id = uuid.uuid4()
    completed = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.COMPLETED,
        report={"frozen": True},
        case_id="CS-1",
    )
    db = MagicMock()
    monkeypatch.setattr(
        "app.modules.radiology.service.mark_finding_processing",
        lambda _db, _fid: None,
    )
    monkeypatch.setattr(
        "app.modules.radiology.service.get_finding_by_id",
        lambda _db, _fid: completed,
    )

    def _should_not_run(*_a, **_k):  # pragma: no cover
        raise AssertionError("pipeline must not run for terminal findings")

    monkeypatch.setattr(
        "app.modules.radiology.service.preprocess_dicom_path",
        _should_not_run,
    )
    process_queued_dicom(db, finding_id=finding_id, file_path="unused.dcm")
