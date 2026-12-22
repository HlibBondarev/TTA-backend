"""Versioned, replayable debug artifact schemas written under ``--debug-dir``.

Every artifact carries ``artifactSchemaVersion`` and ``artifactType``. Field names are camelCase
like the draft contract, except the embedded Gemini Pass 1 payload, which keeps the model's
snake_case wire format so it can be validated back into :class:`Pass1ChunkResult` unchanged.

Artifacts never contain API keys, uploaded file URIs or lineup names: lineups are referenced by
ids and cap numbers only, and free-text fields are redacted before writing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import Field

from video_analyzer.pass1.anchor_decisions import AnchorDecisionKind
from video_analyzer.pass1.goal_linker import GoalLinkOutcome
from video_analyzer.pass1.models import ActingTeam, AttackDirection, GoalSide, Pass1ChunkResult
from video_analyzer.schemas.draft import CamelCaseModel, GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.profile import GoalCue, StoppageReason
from video_analyzer.verifier.models import GoalCauseStatus, VerdictKind, VerdictStatus

ARTIFACT_SCHEMA_VERSION: int = 1

PASS1_DIRNAME = "pass1"
VERIFIER_DIRNAME = "verifier"
PIPELINE_DIRNAME = "pipeline"
MERGED_CANDIDATES_FILENAME = "merged_candidates.json"
ANCHOR_RECONCILIATION_FILENAME = "anchor_reconciliation.json"
VERDICTS_FILENAME = "verdicts.json"
PERIOD_SEGMENTATION_FILENAME = "period_segmentation.json"
GOAL_LINKS_FILENAME = "goal_links.json"
GOAL_CAUSES_FILENAME = "goal_causes.json"
STAGES_FILENAME = "stages.json"
CHUNK_RAW_GLOB = "chunk_*_raw.json"


def chunk_raw_path(debug_dir: Path, chunk_index: int) -> Path:
    """Return ``pass1/chunk_NNN_raw.json`` for ``chunk_index``."""
    return debug_dir / PASS1_DIRNAME / f"chunk_{chunk_index:03d}_raw.json"


def merged_candidates_path(debug_dir: Path) -> Path:
    """Return ``pass1/merged_candidates.json``."""
    return debug_dir / PASS1_DIRNAME / MERGED_CANDIDATES_FILENAME


def anchor_reconciliation_path(debug_dir: Path) -> Path:
    """Return ``pass1/anchor_reconciliation.json``."""
    return debug_dir / PASS1_DIRNAME / ANCHOR_RECONCILIATION_FILENAME


def period_segmentation_path(debug_dir: Path) -> Path:
    """Return ``pipeline/period_segmentation.json``."""
    return debug_dir / PIPELINE_DIRNAME / PERIOD_SEGMENTATION_FILENAME


def goal_links_path(debug_dir: Path) -> Path:
    """Return ``pipeline/goal_links.json``."""
    return debug_dir / PIPELINE_DIRNAME / GOAL_LINKS_FILENAME


def verdicts_path(debug_dir: Path) -> Path:
    """Return ``verifier/verdicts.json``."""
    return debug_dir / VERIFIER_DIRNAME / VERDICTS_FILENAME


def goal_causes_path(debug_dir: Path) -> Path:
    """Return ``verifier/goal_causes.json``."""
    return debug_dir / VERIFIER_DIRNAME / GOAL_CAUSES_FILENAME


def stages_path(debug_dir: Path) -> Path:
    """Return ``pipeline/stages.json``."""
    return debug_dir / PIPELINE_DIRNAME / STAGES_FILENAME


class _Artifact(CamelCaseModel):
    """Fields shared by every artifact file."""

    artifact_schema_version: int = ARTIFACT_SCHEMA_VERSION
    job_id: UUID


# ----------------------------------------------------------------------------- Pass 1 chunks


class Pass1ChunkRawArtifact(_Artifact):
    """Parsed Gemini Pass 1 response of one chunk, before timeline normalization."""

    artifact_type: Literal["pass1_chunk_raw"] = "pass1_chunk_raw"
    chunk_index: int
    start_sec: float
    end_sec: float
    model_name: str | None = None
    prompt_sha256: str | None = None
    response: Pass1ChunkResult
    token_usage: GeminiTokenUsage | None = None


# ----------------------------------------------------------------------------- Deduplication


class MergeMemberRecord(CamelCaseModel):
    """One raw Pass 1 event folded into a merged candidate."""

    raw_event_id: str
    chunk_index: int
    event_index: int
    video_time_sec: float
    confidence: float


class MergedCandidateRecord(CamelCaseModel):
    """One post-deduplication candidate, captured before verification mutates it."""

    candidate_id: str
    video_time_sec: float
    period_number: int
    event_definition_id: UUID
    prompt_code: str
    acting_team: ActingTeam
    tracked_attack_direction: AttackDirection
    actor_bbox_normalized: list[float] | None = None
    pool_zone_hint: str | None = None
    goal_side: GoalSide | None = None
    cap_color_hint: str | None = None
    confidence: float
    needs_review: bool
    review_reasons: list[str] = Field(default_factory=list)
    evidence: str | None = None
    source_chunks: list[int] = Field(default_factory=list)
    merged_from: list[MergeMemberRecord] = Field(default_factory=list)


class MergedCandidatesArtifact(_Artifact):
    """Deduplicated Pass 1 candidates with merge provenance and label-conflict groups."""

    artifact_type: Literal["pass1_merged_candidates"] = "pass1_merged_candidates"
    raw_event_count: int
    candidates: list[MergedCandidateRecord] = Field(default_factory=list)
    conflict_groups: list[list[str]] = Field(default_factory=list)


# ----------------------------------------------------------------------------- Anchors


class AnchorInputRecord(CamelCaseModel):
    """One raw Pass 1 anchor received by the reconciler."""

    input_id: int
    raw_anchor_id: str
    chunk_index: int
    anchor_index: int
    offset_sec: float
    video_time_sec: float
    period_number: int
    type: TimeAnchorType
    confidence: float
    evidence: str | None = None
    # Absent in artifacts written before #211.
    stoppage_reason: StoppageReason | None = None


class AnchorOutputRecord(CamelCaseModel):
    """One reconciled anchor and the inputs that were kept or collapsed into it."""

    anchor_id: str
    video_time_sec: float
    period_number: int
    type: TimeAnchorType
    confidence: float
    needs_review: bool
    evidence: str | None = None
    source_input_ids: list[int] = Field(default_factory=list)
    # Absent in artifacts written before #211.
    stoppage_reason: StoppageReason | None = None


class AnchorDecisionRecord(CamelCaseModel):
    """The reconciler's decision for one input anchor."""

    input_id: int
    decision: AnchorDecisionKind
    reason: str
    period_number: int
    type: TimeAnchorType
    video_time_sec: float
    anchor_id: str | None = None


class AnchorReconciliationArtifact(_Artifact):
    """Input anchors, reconciled anchors and one decision per input anchor."""

    artifact_type: Literal["pass1_anchor_reconciliation"] = "pass1_anchor_reconciliation"
    inputs: list[AnchorInputRecord] = Field(default_factory=list)
    outputs: list[AnchorOutputRecord] = Field(default_factory=list)
    decisions: list[AnchorDecisionRecord] = Field(default_factory=list)


# ----------------------------------------------------------------------------- Verifier


class VerdictArtifactRecord(CamelCaseModel):
    """One verified item: its clip window, the verdict and what happened to the candidate."""

    item_id: int
    item_kind: Literal["event", "anchor"]
    subject_id: str | None = None
    video_time_sec: float
    period_number: int
    label: str
    event_definition_id: UUID | None = None
    clip_start_sec: float
    clip_end_sec: float
    fps: int
    status: VerdictStatus
    verdict: VerdictKind | None = None
    relabel_prompt_code: str | None = None
    relabel_event_definition_id: UUID | None = None
    retime_offset_sec: float | None = None
    acting_team: ActingTeam | None = None
    is_live_play: bool | None = None
    actor_cap_color: str | None = None
    confidence: float | None = None
    rationale: str | None = None
    # Stoppage reason the verifier reported (#211); absent in earlier artifacts.
    stoppage_reason: StoppageReason | None = None
    # Post-goal cues the verifier reported for a goal clip (#212); absent in earlier artifacts.
    goal_cues: list[GoalCue] | None = None
    # Actor box and clip-relative time the verifier reported (#213); absent in earlier artifacts.
    actor_bbox_normalized: list[float] | None = None
    actor_time_sec: float | None = None
    final_label: str | None = None
    final_event_definition_id: UUID | None = None
    final_video_time_sec: float | None = None
    # Verifier model the item was routed to; ``None`` for a skipped item, absent in artifacts
    # written before the tiered verifier (#265).
    model_name: str | None = None
    survived: bool


class VerdictsArtifact(_Artifact):
    """Every verifier verdict of the job (empty when the stage was disabled or failed open)."""

    artifact_type: Literal["verifier_verdicts"] = "verifier_verdicts"
    verifier_enabled: bool
    model_name: str | None = None
    verdicts: list[VerdictArtifactRecord] = Field(default_factory=list)


class GoalCauseArtifactRecord(CamelCaseModel):
    """One goal back-tracking clip (#182) and what its answer changed."""

    item_id: int
    goal_id: str
    goal_video_time_sec: float
    goal_event_definition_id: UUID
    clip_start_sec: float
    clip_end_sec: float
    status: GoalCauseStatus
    cause_id: str | None = None
    cause_prompt_code: str | None = None
    cause_event_definition_id: UUID | None = None
    cause_video_time_sec: float | None = None
    confidence: float | None = None
    rationale: str | None = None
    # Sanitized actor box of the cause and the absolute video time it was localized at (#213);
    # absent in earlier artifacts.
    actor_bbox_normalized: list[float] | None = None
    actor_time_sec: float | None = None


class GoalCausesArtifact(_Artifact):
    """Every goal back-tracking outcome of the job (empty when none ran)."""

    artifact_type: Literal["verifier_goal_causes"] = "verifier_goal_causes"
    goal_causes: list[GoalCauseArtifactRecord] = Field(default_factory=list)


# ----------------------------------------------------------------------------- Periods


class SegmentedPeriodRecord(CamelCaseModel):
    """One chronological period and how its boundaries were obtained."""

    period_number: int
    start_anchor_id: str
    start_sec: float
    start_inferred: bool
    end_anchor_id: str
    end_sec: float
    end_inferred: bool
    active_sec: float
    anchored: bool


class PeriodAssignmentRecord(CamelCaseModel):
    """Period of one anchor or event before and after chronological segmentation."""

    subject_id: str
    subject_kind: Literal["event", "anchor"]
    video_time_sec: float
    previous_period_number: int | None = None
    period_number: int
    needs_review: bool
    review_reasons: list[str] = Field(default_factory=list)


class DiscardedAnchorRecord(CamelCaseModel):
    """An anchor removed by chronological segmentation."""

    anchor_id: str
    type: TimeAnchorType
    video_time_sec: float
    period_number: int
    reason: str


class PeriodSegmentationArtifact(_Artifact):
    """Chronological periods, boundary inference and every period reassignment."""

    artifact_type: Literal["period_segmentation"] = "period_segmentation"
    observed_boundaries: int
    inferred_boundaries: int
    periods: list[SegmentedPeriodRecord] = Field(default_factory=list)
    assignments: list[PeriodAssignmentRecord] = Field(default_factory=list)
    discarded: list[DiscardedAnchorRecord] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# ----------------------------------------------------------------------------- Goal links


class GoalLinkRecord(CamelCaseModel):
    """The ``isLeadToGoal`` decision for one goal."""

    goal_id: str
    goal_video_time_sec: float
    goal_event_definition_id: UUID
    period_number: int
    outcome: GoalLinkOutcome
    cause_id: str | None = None
    cause_video_time_sec: float | None = None
    cause_event_definition_id: UUID | None = None
    cause_class: str | None = None
    active_sec: float | None = None


class GoalLinksArtifact(_Artifact):
    """Deterministic goal-to-cause links behind every ``isLeadToGoal`` flag of the draft."""

    artifact_type: Literal["goal_links"] = "goal_links"
    links: list[GoalLinkRecord] = Field(default_factory=list)


# ----------------------------------------------------------------------------- Stages


class StageRecord(CamelCaseModel):
    """Counts and ids entering and leaving one pipeline stage."""

    name: str
    input_count: int
    output_count: int
    input_ids: list[str] = Field(default_factory=list)
    output_ids: list[str] = Field(default_factory=list)


class StagesArtifact(_Artifact):
    """Stage-by-stage flow of candidates and anchors through the pipeline."""

    artifact_type: Literal["pipeline_stages"] = "pipeline_stages"
    stages: list[StageRecord] = Field(default_factory=list)
    draft_event_ids: dict[str, UUID] = Field(default_factory=dict)
