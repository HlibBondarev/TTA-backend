"""Run manifest of a ``replay-pass2`` debug directory.

The manifest binds the per-event Pass 2 records of a rerun to its ``jobId`` so that track ids
labelled on one run can never be scored against another (#206). Track ids are only meaningful
inside the run that produced them.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.schemas.draft import CamelCaseModel

PASS2_RUN_MANIFEST_NAME = "pass2_run.json"
PASS2_RUN_SCHEMA_VERSION = 1


class Pass2RunManifestError(ValueError):
    """Raised when a run manifest cannot be read or is malformed."""


class Pass2RunManifest(CamelCaseModel):
    """Identity and cost counters of one Pass 2 replay run."""

    artifact_schema_version: Literal[1] = PASS2_RUN_SCHEMA_VERSION
    job_id: UUID
    source_job_id: UUID
    skip_ocr: bool
    event_count: int
    detector_calls: int | None = None
    """Filled when the run finishes; ``None`` marks an interrupted run."""


def manifest_path(debug_dir: Path) -> Path:
    """Where the manifest of ``debug_dir`` lives."""
    return Path(debug_dir) / PASS2_RUN_MANIFEST_NAME


def write_manifest(debug_dir: Path, manifest: Pass2RunManifest) -> Path:
    """Write (or rewrite) the manifest of the run that owns ``debug_dir``."""
    path = manifest_path(debug_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = manifest.model_dump(mode="json", by_alias=True)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return path


def read_manifest(debug_dir: Path) -> Pass2RunManifest | None:
    """The manifest of ``debug_dir``; ``None`` when the directory has none (e.g. a v4 run).

    Raises:
        Pass2RunManifestError: When the file exists but is unreadable or invalid.
    """
    path = manifest_path(debug_dir)
    if not path.is_file():
        return None
    try:
        return Pass2RunManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError, ValidationError) as exc:
        raise Pass2RunManifestError(f"Cannot read run manifest {path}: {exc}") from exc
