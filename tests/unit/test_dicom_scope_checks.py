"""Tasks 08 / 11 / 12 — header scope checks run before decode and before any LLM call."""

from __future__ import annotations

import uuid
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from pydicom.dataelem import DataElement
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from app.core.config import Settings
from app.modules.radiology import preprocess
from app.modules.radiology.models import FindingsStatus
from app.modules.radiology.preprocess import (
    DicomPreprocessError,
    UnsupportedDicomError,
    get_pixel_array,
    preprocess_dicom_bytes,
    validate_dicom_for_inference,
)
from app.modules.radiology.service import PermanentPipelineError, process_queued_dicom

_ALLOWED = frozenset({"DX", "CR"})


def _build_dataset(
    *,
    modality: str | None = "DX",
    rows: int = 8,
    columns: int = 8,
    frames: str | int | None = None,
    pixel_frames: int = 1,
) -> FileDataset:
    """Tiny synthetic grayscale DICOM; header values are independent of pixels."""
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1.1"
    meta.MediaStorageSOPInstanceUID = generate_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(None, {}, file_meta=meta, preamble=b"\0" * 128)
    if modality is not None:
        ds.Modality = modality
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.Rows = rows
    ds.Columns = columns
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    if frames is not None:
        ds.NumberOfFrames = frames
    # Small real pixel buffer; for oversize cases it deliberately does not match
    # Rows x Columns — the header check must reject before anyone reads it.
    pixel_rows, pixel_cols = min(rows, 8), min(columns, 8)
    pixels = np.arange(
        pixel_frames * pixel_rows * pixel_cols, dtype=np.uint16
    )
    ds.PixelData = pixels.tobytes()
    return ds


def _to_bytes(ds: FileDataset) -> bytes:
    buf = BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        preprocess, "get_settings", lambda: Settings(_env_file=None)
    )


# ---------------------------------------------------------------------------
# Settings defaults
# ---------------------------------------------------------------------------


def test_settings_defaults_allow_dx_cr_and_cap_pixels() -> None:
    cfg = Settings(_env_file=None)
    assert cfg.allowed_modalities_set == frozenset({"DX", "CR"})
    assert cfg.max_dicom_pixels == 25_000_000


def test_allowed_modalities_env_is_parsed_case_insensitively() -> None:
    cfg = Settings(_env_file=None, RADIOLOGY_ALLOWED_MODALITIES=" dx, cr ,, ")
    assert cfg.allowed_modalities_set == frozenset({"DX", "CR"})


# ---------------------------------------------------------------------------
# Task 11 — modality
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("modality", ["DX", "CR", "dx"])
def test_allowed_modality_passes_and_decodes(modality: str) -> None:
    result = preprocess_dicom_bytes(_to_bytes(_build_dataset(modality=modality)))
    assert result.image_u8.shape == (8, 8)


@pytest.mark.parametrize("modality", ["CT", "MR", "US", "XA"])
def test_other_modality_is_rejected(modality: str) -> None:
    with pytest.raises(UnsupportedDicomError, match="Unsupported DICOM modality"):
        preprocess_dicom_bytes(_to_bytes(_build_dataset(modality=modality)))


def test_missing_modality_is_rejected() -> None:
    with pytest.raises(UnsupportedDicomError, match="missing"):
        preprocess_dicom_bytes(_to_bytes(_build_dataset(modality=None)))


def test_body_part_is_not_used_to_accept_a_wrong_modality() -> None:
    ds = _build_dataset(modality="CT")
    ds.BodyPartExamined = "CHEST"
    with pytest.raises(UnsupportedDicomError):
        preprocess_dicom_bytes(_to_bytes(ds))


def test_modality_list_is_configurable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        preprocess,
        "get_settings",
        lambda: Settings(_env_file=None, RADIOLOGY_ALLOWED_MODALITIES="DX"),
    )
    with pytest.raises(UnsupportedDicomError):
        preprocess_dicom_bytes(_to_bytes(_build_dataset(modality="CR")))


# ---------------------------------------------------------------------------
# Task 12 — single frame only
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("frames", [None, "1", 1])
def test_single_frame_or_missing_tag_passes(frames: str | int | None) -> None:
    result = preprocess_dicom_bytes(_to_bytes(_build_dataset(frames=frames)))
    assert result.image_u8.shape == (8, 8)


@pytest.mark.parametrize("frames", ["2", 3, "10"])
def test_multi_frame_is_rejected_not_truncated(frames: str | int) -> None:
    with pytest.raises(UnsupportedDicomError, match="Multi-frame"):
        preprocess_dicom_bytes(
            _to_bytes(_build_dataset(frames=frames, pixel_frames=int(frames)))
        )


@pytest.mark.parametrize("frames", ["abc", "0", "-2"])
def test_invalid_frame_count_is_rejected(frames: str) -> None:
    ds = _build_dataset()
    # Malformed file: wrong VR (LO) so pydicom does not coerce/reject the value.
    ds.add(DataElement(0x00280008, "LO", frames))
    with pytest.raises(UnsupportedDicomError, match="NumberOfFrames"):
        validate_dicom_for_inference(
            ds, allowed_modalities=_ALLOWED, max_pixels=25_000_000
        )


def test_decoded_stack_is_rejected_even_if_header_claims_single_frame() -> None:
    """get_pixel_array must never silently pick frame 0."""
    ds = _build_dataset(frames=3, pixel_frames=3)
    with pytest.raises(UnsupportedDicomError, match="Multi-frame"):
        get_pixel_array(ds)


# ---------------------------------------------------------------------------
# Task 08 — declared image size, checked before decode
# ---------------------------------------------------------------------------


def test_size_at_limit_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        preprocess,
        "get_settings",
        lambda: Settings(_env_file=None, MAX_DICOM_PIXELS=64),
    )
    result = preprocess_dicom_bytes(_to_bytes(_build_dataset(rows=8, columns=8)))
    assert result.image_u8.shape == (8, 8)


def test_size_over_limit_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        preprocess,
        "get_settings",
        lambda: Settings(_env_file=None, MAX_DICOM_PIXELS=63),
    )
    with pytest.raises(UnsupportedDicomError, match="too large"):
        preprocess_dicom_bytes(_to_bytes(_build_dataset(rows=8, columns=8)))


def test_decompression_bomb_header_is_rejected_without_decoding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _must_not_decode(_ds):  # pragma: no cover
        raise AssertionError("pixels must not be decoded for an oversize header")

    monkeypatch.setattr(preprocess, "get_pixel_array", _must_not_decode)
    bomb = _build_dataset(rows=60000, columns=60000)
    with pytest.raises(UnsupportedDicomError, match="too large"):
        preprocess_dicom_bytes(_to_bytes(bomb))


def test_default_cap_accepts_large_format_chest_xray() -> None:
    """17x17 in at 100 micron (~4318 px square) must not be rejected."""
    ds = _build_dataset(rows=4318, columns=4318)
    validate_dicom_for_inference(
        ds, allowed_modalities=_ALLOWED, max_pixels=25_000_000
    )


@pytest.mark.parametrize("tag", ["Rows", "Columns"])
def test_missing_dimensions_are_rejected(tag: str) -> None:
    ds = _build_dataset()
    delattr(ds, tag)
    with pytest.raises(UnsupportedDicomError, match=tag):
        validate_dicom_for_inference(
            ds, allowed_modalities=_ALLOWED, max_pixels=25_000_000
        )


def test_checks_run_in_order_modality_first() -> None:
    ds = _build_dataset(modality="CT", rows=60000, columns=60000, frames=5)
    with pytest.raises(UnsupportedDicomError, match="modality"):
        validate_dicom_for_inference(
            ds, allowed_modalities=_ALLOWED, max_pixels=25_000_000
        )


def test_unsupported_error_is_a_preprocess_error() -> None:
    """Service catches DicomPreprocessError → permanent failure."""
    assert issubclass(UnsupportedDicomError, DicomPreprocessError)


# ---------------------------------------------------------------------------
# Service: permanent failure, no retry, LLM never called
# ---------------------------------------------------------------------------


def _write_dicom(tmp_path: Path, ds: FileDataset) -> Path:
    path = tmp_path / "case.dcm"
    ds.save_as(str(path), enforce_file_format=True)
    return path


@pytest.mark.parametrize(
    "ds_kwargs",
    [
        {"modality": "CT"},
        {"frames": "4", "pixel_frames": 4},
        {"rows": 60000, "columns": 60000},
    ],
    ids=["wrong-modality", "multi-frame", "oversize"],
)
def test_rejected_dicom_fails_job_permanently_and_never_calls_llm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    ds_kwargs: dict,
) -> None:
    finding_id = uuid.uuid4()
    db = MagicMock()
    row = SimpleNamespace(
        id=finding_id,
        status=FindingsStatus.PROCESSING,
        case_id="CS-1",
        source_file="case.dcm",
    )
    failed_calls: list[str] = []

    monkeypatch.setattr(
        "app.modules.radiology.service.mark_finding_processing",
        lambda _db, _fid: row,
    )
    monkeypatch.setattr(
        "app.modules.radiology.service.mark_finding_failed",
        lambda _db, _fid, *, error_message: failed_calls.append(error_message),
    )
    monkeypatch.setattr(
        "app.modules.radiology.service._persist_token_usage_best_effort",
        lambda *_a, **_k: None,
    )

    def _llm_must_not_run(*_a, **_k):  # pragma: no cover
        raise AssertionError("LLM / provider must not be called for rejected DICOM")

    monkeypatch.setattr("app.modules.radiology.service._run_findings", _llm_must_not_run)
    monkeypatch.setattr(
        "app.modules.radiology.service.resolve_llm_selection", _llm_must_not_run
    )
    monkeypatch.setattr(
        "app.modules.radiology.service.save_preprocessed_image", _llm_must_not_run
    )

    path = _write_dicom(tmp_path, _build_dataset(**ds_kwargs))
    with pytest.raises(PermanentPipelineError):
        process_queued_dicom(
            db,
            finding_id=finding_id,
            file_path=path,
            settings=Settings(_env_file=None),
        )

    assert len(failed_calls) == 1
    assert failed_calls[0]
