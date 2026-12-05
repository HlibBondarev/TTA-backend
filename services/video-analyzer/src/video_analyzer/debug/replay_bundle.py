"""Typed loader for the replayable debug artifacts of one analysis run.

Later offline stages (deterministic re-runs of dedup, reconciliation, verification and dead-time
filtering) build on :func:`load_replay_bundle`. Missing artifacts load as ``None`` (or an empty
chunk list) so partial or interrupted runs stay inspectable; malformed or unsupported artifacts
raise :class:`ReplayBundleError`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import BaseModel, ValidationError

from video_analyzer.debug.models import (
    ARTIFACT_SCHEMA_VERSION,
    CHUNK_RAW_GLOB,
    PASS1_DIRNAME,
    AnchorReconciliationArtifact,
    GoalCausesArtifact,
    GoalLinksArtifact,
    MergedCandidatesArtifact,
    Pass1ChunkRawArtifact,
    PeriodSegmentationArtifact,
    StagesArtifact,
    VerdictsArtifact,
    anchor_reconciliation_path,
    goal_causes_path,
    goal_links_path,
    merged_candidates_path,
    period_segmentation_path,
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
    period_segmentation: PeriodSegmentationArtifact | None = None
    goal_links: GoalLinksArtifact | None = None
    stages: StagesArtifact | None = None
    goal_causes: GoalCausesArtifact | None = None


def load_replay_bundle(debug_dir: Path) -> ReplayBundle:
    """Load every replay artifact found under ``debug_dir``.

    Args:
        debug_dir: The directory passed to ``analyze --debug-dir``.

    Returns:
        The validated bundle; chunks are ordered by chunk index.

    Raises:
        ReplayBundleError: When ``debug_dir`` is not a directory, an artifact is not valid UTF-8
            JSON, fails validation, has an unsupported ``artifactSchemaVersion``, or the
            artifacts belong to more than one job.
    """
    root = Path(debug_dir)
    if not root.is_dir():
        raise ReplayBundleError(f"Debug directory not found: {root}")
    chunks = [_load(path, Pass1ChunkRawArtifact, root) for path in _chunk_paths(root)]
    bundle = ReplayBundle(
        debug_dir=root,
        chunks=sorted(chunks, key=lambda chunk: chunk.chunk_index),
        merged_candidates=_load_optional(
            merged_candidates_path(root), MergedCandidatesArtifact, root
        ),
        anchor_reconciliation=_load_optional(
            anchor_reconciliation_path(root), AnchorReconciliationArtifact, root
        ),
        verdicts=_load_optional(verdicts_path(root), VerdictsArtifact, root),
        period_segmentation=_load_optional(
            period_segmentation_path(root), PeriodSegmentationArtifact, root
        ),
        goal_links=_load_optional(goal_links_path(root), GoalLinksArtifact, root),
        stages=_load_optional(stages_path(root), StagesArtifact, root),
        goal_causes=_load_optional(goal_causes_path(root), GoalCausesArtifact, root),
    )
    _ensure_single_job(bundle)
    return bundle


def replay_bundle_paths(debug_dir: Path) -> list[Path]:
    """Every existing file :func:`load_replay_bundle` reads from ``debug_dir``.

    Paths are as the loader opens them (through any symlinked directory); callers that must
    never overwrite a consumed artifact compare their outputs against these files.
    """
    root = Path(debug_dir)
    if not root.is_dir():
        return []
    optional = (
        merged_candidates_path(root),
        anchor_reconciliation_path(root),
        verdicts_path(root),
        period_segmentation_path(root),
        goal_links_path(root),
        stages_path(root),
        goal_causes_path(root),
    )
    return [*_chunk_paths(root), *(path for path in optional if path.is_file())]


def _chunk_paths(root: Path) -> list[Path]:
    return sorted((root / PASS1_DIRNAME).glob(CHUNK_RAW_GLOB))


def _ensure_single_job(bundle: ReplayBundle) -> None:
    """Reject a bundle that mixes artifacts of different jobs (e.g. a reused debug dir)."""
    artifacts = [
        *bundle.chunks,
        bundle.merged_candidates,
        bundle.anchor_reconciliation,
        bundle.verdicts,
        bundle.period_segmentation,
        bundle.goal_links,
        bundle.stages,
        bundle.goal_causes,
    ]
    job_ids = {str(artifact.job_id) for artifact in artifacts if artifact is not None}
    if len(job_ids) > 1:
        raise ReplayBundleError(
            f"Debug directory {bundle.debug_dir} mixes artifacts of jobs {sorted(job_ids)}."
        )


def _within(root: Path, path: Path) -> Path:
    """``path`` made absolute, only if it stays lexically inside the debug directory ``root``.

    Symlinked artifact directories stay supported (links are not resolved); ``..`` traversal
    out of ``root`` is refused.

    Raises:
        ReplayBundleError: When the artifact path leaves ``root``.
    """
    base = os.path.abspath(root)
    target = os.path.abspath(path)
    if os.path.commonpath([base, target]) != base:
        raise ReplayBundleError(f"Debug artifact {path} is outside {root}.")
    return Path(target)


def _load_optional[T: BaseModel](path: Path, model: type[T], root: Path) -> T | None:
    return _load(path, model, root) if path.is_file() else None


def _load[T: BaseModel](path: Path, model: type[T], root: Path) -> T:
    path = _within(root, path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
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
