"""Typed loader for the replayable debug artifacts of one analysis run.

Later offline stages (deterministic re-runs of dedup, reconciliation, verification and dead-time
filtering) build on :func:`load_replay_bundle`. Missing artifacts load as ``None`` (or an empty
chunk list) so partial or interrupted runs stay inspectable; malformed or unsupported artifacts
raise :class:`ReplayBundleError`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ValidationError

from video_analyzer.debug.models import (
    ARTIFACT_SCHEMA_VERSION,
    CHUNK_RAW_GLOB,
    PASS1_DIRNAME,
    AnchorReconciliationArtifact,
    MergedCandidatesArtifact,
    Pass1ChunkRawArtifact,
    StagesArtifact,
    VerdictsArtifact,
    anchor_reconciliation_path,
    merged_candidates_path,
    stages_path,
    verdicts_path,
)

_SCHEMA_VERSION_KEY = "artifactSchemaVersion"


class ReplayBundleError(ValueError):
    """Raised when a debug directory or one of its artifacts cannot be loaded."""


@dataclass(slots=True)
class ReplayBundle:
    """All replay artifacts of one run, loaded and validated."""

    debug_dir: Path
    chunks: list[Pass1ChunkRawArtifact] = field(default_factory=list)
    merged_candidates: MergedCandidatesArtifact | None = None
    anchor_reconciliation: AnchorReconciliationArtifact | None = None
    verdicts: VerdictsArtifact | None = None
    stages: StagesArtifact | None = None


def load_replay_bundle(debug_dir: Path) -> ReplayBundle:
    """Load every replay artifact found under ``debug_dir``.

    Args:
        debug_dir: The directory passed to ``analyze --debug-dir``.

    Returns:
        The validated bundle; chunks are ordered by chunk index.

    Raises:
        ReplayBundleError: When ``debug_dir`` is not a directory, an artifact is not valid JSON,
            fails validation, or has an unsupported ``artifactSchemaVersion``.
    """
    root = Path(debug_dir)
    if not root.is_dir():
        raise ReplayBundleError(f"Debug directory not found: {root}")
    chunks = [
        _load(path, Pass1ChunkRawArtifact)
        for path in sorted((root / PASS1_DIRNAME).glob(CHUNK_RAW_GLOB))
    ]
    return ReplayBundle(
        debug_dir=root,
        chunks=sorted(chunks, key=lambda chunk: chunk.chunk_index),
        merged_candidates=_load_optional(merged_candidates_path(root), MergedCandidatesArtifact),
        anchor_reconciliation=_load_optional(
            anchor_reconciliation_path(root), AnchorReconciliationArtifact
        ),
        verdicts=_load_optional(verdicts_path(root), VerdictsArtifact),
        stages=_load_optional(stages_path(root), StagesArtifact),
    )


def _load_optional[T: BaseModel](path: Path, model: type[T]) -> T | None:
    return _load(path, model) if path.is_file() else None


def _load[T: BaseModel](path: Path, model: type[T]) -> T:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayBundleError(f"Cannot read debug artifact {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ReplayBundleError(f"Debug artifact {path} is not a JSON object.")
    version = payload.get(_SCHEMA_VERSION_KEY)
    if version != ARTIFACT_SCHEMA_VERSION:
        raise ReplayBundleError(
            f"Debug artifact {path} has unsupported {_SCHEMA_VERSION_KEY} {version!r} "
            f"(expected {ARTIFACT_SCHEMA_VERSION})."
        )
    try:
        return model.model_validate(payload)
    except ValidationError as exc:
        raise ReplayBundleError(f"Debug artifact {path} failed validation: {exc}") from exc
