"""Draft output and TTA domain contract schemas."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic.alias_generators import to_camel

from video_analyzer.sport.water_polo_ids import GOAL_ROLE_EVENT_DEFINITION_IDS

GOAL_FLAGGED_AS_LEAD_TO_GOAL: str = "GOAL_FLAGGED_AS_LEAD_TO_GOAL"
# Goal-role system definitions of every supported sport: a goal is what an isLeadToGoal cause
# leads to, never a cause itself.
_GOAL_ROLE_EVENT_DEFINITION_IDS: frozenset[UUID] = frozenset(GOAL_ROLE_EVENT_DEFINITION_IDS)


class CamelCaseModel(BaseModel):
    """Base schema configured for camelCase JSON serialization matching TTA.WebAPI."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        use_enum_values=True,
    )


class TimeAnchorType(StrEnum):
    """Matches TTA.DataAccess.Enums.TimeAnchorType serialized as strings."""

    PERIOD_START = "PeriodStart"
    PERIOD_END = "PeriodEnd"
    STOPPAGE_START = "StoppageStart"
    STOPPAGE_END = "StoppageEnd"


class FoulImpact(StrEnum):
    """Matches TTA.DataAccess.Enums.FoulImpact serialized as strings."""

    NONE = "None"
    PERSONAL_FOUL = "PersonalFoul"
    DISQUALIFICATION_WITH_SUB = "DisqualificationWithSub"
    DISQUALIFICATION_NO_SUB = "DisqualificationNoSub"


class PossessionChange(StrEnum):
    """Matches TTA.DataAccess.Enums.PossessionChange serialized as strings.

    It is told from the view of the team of the event: after a steal that team has the ball
    (``GAINED``), after a turnover the other one (``LOST``).
    """

    NONE = "None"
    GAINED = "Gained"
    LOST = "Lost"


class CandidateLineup(CamelCaseModel):
    """Ranked candidate lineup suggestion when cap identity cannot be auto-confirmed."""

    match_lineup_id: UUID
    cap_number: int = Field(ge=0)
    score: float = Field(ge=0.0, le=1.0)
    reason: str


class VideoMetadata(CamelCaseModel):
    """Video stream metadata and T0 timestamp alignment provenance."""

    duration_sec: float = Field(ge=0.0)
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    fps: float = Field(ge=0.0)
    has_audio: bool
    video_start_utc: datetime
    video_start_utc_source: Literal["provided", "derived_safe_past", "clamped_from_future"]


class ModelMetadata(CamelCaseModel):
    """Identifies the models and providers used to produce the draft."""

    pass1_vlm_model: str
    detector_provider: str
    detector_model: str
    tracker: str
    cap_resolver: str
    pass2_cap_model: str | None = None
    verifier_model: str | None = None
    # Fast verifier tier; ``None`` when the verifier is off or uses a single model.
    verifier_fast_model: str | None = None


class DraftTimeAnchor(CamelCaseModel):
    """Detected match timeline anchor (period boundaries or stoppages)."""

    id: UUID
    period_number: int = Field(ge=1)
    type: TimeAnchorType
    video_time_sec: float = Field(ge=0.0)
    timestamp: datetime
    confidence: float = Field(ge=0.0, le=1.0)
    needs_review: bool = False
    evidence: str | None = None


class BaseDraftEvent(CamelCaseModel):
    """Fields shared by the draft events of the single-team pipeline and of Match Studio."""

    id: UUID
    event_definition_id: UUID
    prompt_code: str
    event_name: str
    is_positive: bool
    is_shot: bool
    period_number: int = Field(ge=1)
    # ``None``: the video does not show the event.
    video_time_sec: float | None = Field(default=None, ge=0.0)
    event_timestamp: datetime
    is_lead_to_goal: bool = False
    match_lineup_id: UUID | None = None
    resolved_cap_number: int | None = None
    candidate_lineup_ids: list[CandidateLineup] = Field(default_factory=list)
    actor_bbox_normalized: list[float] | None = None
    pool_zone_hint: str | None = None
    event_confidence: float = Field(ge=0.0, le=1.0)
    cap_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    needs_review: bool = True
    review_reasons: list[str] = Field(default_factory=list)
    location_x: float | None = Field(default=None, ge=0.0, le=100.0)
    location_y: float | None = Field(default=None, ge=0.0, le=100.0)
    shot_location_x: float | None = Field(default=None, ge=0.0, le=100.0)
    shot_location_y: float | None = Field(default=None, ge=0.0, le=100.0)

    @model_validator(mode="after")
    def _reject_goal_flagged_as_lead_to_goal(self) -> BaseDraftEvent:
        if self.is_lead_to_goal and self.event_definition_id in _GOAL_ROLE_EVENT_DEFINITION_IDS:
            raise ValueError(
                f"{GOAL_FLAGGED_AS_LEAD_TO_GOAL}: goal event {self.event_definition_id} cannot "
                "have isLeadToGoal=true."
            )
        return self


class DraftEvent(BaseDraftEvent):
    """Candidate TTA game event produced for Human-in-the-Loop review."""

    video_time_sec: float = Field(ge=0.0)


class DraftPlayerPresence(CamelCaseModel):
    """Closed player presence interval. Open (null) timeOut values are strictly disallowed."""

    id: UUID
    match_lineup_id: UUID
    period_number: int = Field(ge=1)
    time_in_video_sec: float = Field(ge=0.0)
    time_out_video_sec: float = Field(gt=0.0)
    time_in: datetime
    time_out: datetime
    confidence: float = Field(ge=0.0, le=1.0)
    source: str = "visual_observation"

    @model_validator(mode="after")
    def _validate_closed_interval(self) -> DraftPlayerPresence:
        if self.time_out_video_sec <= self.time_in_video_sec:
            raise ValueError("time_out_video_sec must be strictly greater than time_in_video_sec.")
        if self.time_out <= self.time_in:
            raise ValueError("time_out must be strictly greater than time_in.")
        return self


class GeminiTokenUsage(CamelCaseModel):
    """Aggregated Gemini API token counters across one or more generate_content calls."""

    call_count: int = Field(default=0, ge=0)
    prompt_tokens: int | None = Field(default=None, ge=0)
    candidates_tokens: int | None = Field(default=None, ge=0)
    thoughts_tokens: int | None = Field(default=None, ge=0)
    cached_content_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    has_unaccounted_tokens: bool = Field(default=False, exclude=True)
    # Model that served the call(s), for per-model pricing of a stage that uses several models;
    # ``None``: the stage's model. Internal: never serialized.
    model_name: str | None = Field(default=None, exclude=True)
    # Whether the Batch API served the call(s), at its reduced rate. Internal: never serialized.
    is_batch: bool = Field(default=False, exclude=True)


GeminiPricingTier = Literal["standard", "batch", "mixed"]
"""Rates behind a cost: those of interactive requests, those of the Batch API, or both."""


class GeminiCostEstimate(CamelCaseModel):
    """Estimated USD cost breakdown derived from Gemini token counters and configured pricing.

    ``pricing_tier`` is ``None`` in drafts that were saved before the Batch API was supported.
    """

    currency: Literal["USD"] = "USD"
    is_estimate: bool = True
    pricing_configured: bool = True
    input_cost_usd: float | None = Field(default=None, ge=0.0)
    output_cost_usd: float | None = Field(default=None, ge=0.0)
    total_cost_usd: float | None = Field(default=None, ge=0.0)
    pricing_tier: GeminiPricingTier | None = None
    note: str | None = None


class GeminiStageUsageDiagnostics(CamelCaseModel):
    """Per-stage Gemini model identifier, token usage, and estimated USD cost."""

    model: str | None = None
    usage: GeminiTokenUsage = Field(default_factory=GeminiTokenUsage)
    estimated_cost: GeminiCostEstimate | None = None


class GeminiUsageDiagnostics(CamelCaseModel):
    """Combined Pass 1, verifier, Pass 2, and total Gemini token usage and estimated USD cost."""

    pass1: GeminiStageUsageDiagnostics = Field(default_factory=GeminiStageUsageDiagnostics)
    verifier: GeminiStageUsageDiagnostics = Field(default_factory=GeminiStageUsageDiagnostics)
    pass2: GeminiStageUsageDiagnostics = Field(default_factory=GeminiStageUsageDiagnostics)
    total: GeminiTokenUsage = Field(default_factory=GeminiTokenUsage)
    estimated_cost: GeminiCostEstimate | None = None


class OrientationRepairDiagnostics(CamelCaseModel):
    """One deterministic polarity repair applied against the match orientation."""

    action: Literal["relabel", "drop"]
    reason: str
    video_time_sec: float
    period_number: int
    pool_zone_hint: str | None = None
    defended_side: Literal["left", "right"]
    from_event_definition_id: UUID
    to_event_definition_id: UUID | None = None


class OrientationDiagnostics(CamelCaseModel):
    """Resolved match-level goal orientation and the repairs it caused."""

    period1_defended_side: Literal["left", "right"] | None = None
    ends_swap_after_period: int | None = None
    source: Literal["runtime_hint", "sprint_lineup", "pass1_tie_break", "unresolved"]
    confidence: float = 0.0
    defended_side_by_period: dict[str, Literal["left", "right"]] = Field(default_factory=dict)
    repairs: list[OrientationRepairDiagnostics] = Field(default_factory=list)
    flagged_unresolved_event_count: int = 0


class PipelineDiagnostics(CamelCaseModel):
    """Execution telemetry and warnings for observability and debugging."""

    pass1_chunks_processed: int = 0
    pass1_raw_candidate_count: int = 0
    deduplicated_event_count: int = 0
    pass2_windows_processed: int = 0
    resolved_actor_count: int = 0
    unresolved_actor_count: int = 0
    warnings: list[str] = Field(default_factory=list)
    timings_sec: dict[str, float] = Field(default_factory=dict)
    gemini_usage: GeminiUsageDiagnostics = Field(default_factory=GeminiUsageDiagnostics)
    orientation: OrientationDiagnostics | None = None


class VideoAnalysisDraft(CamelCaseModel):
    """Top-level structured draft payload produced by the hybrid analysis pipeline."""

    schema_version: str = "1.0"
    job_id: UUID
    match_id: UUID
    tracked_team_id: UUID
    status: Literal["completed", "failed", "cancelled"] = "completed"
    video_metadata: VideoMetadata
    model_metadata: ModelMetadata
    time_anchors: list[DraftTimeAnchor] = Field(default_factory=list)
    events: list[DraftEvent] = Field(default_factory=list)
    player_presences: list[DraftPlayerPresence] = Field(default_factory=list)
    diagnostics: PipelineDiagnostics = Field(default_factory=PipelineDiagnostics)
