"""Schemas of the dual-team analysis: requests, the draft and the evidence behind it."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import ConfigDict, Field

from video_analyzer.pass1.models import (
    ATTACK_DIRECTION_UNKNOWN,
    AttackDirection,
    GoalSide,
)
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.schemas.draft import (
    BaseDraftEvent,
    CamelCaseModel,
    DraftPlayerPresence,
    DraftTimeAnchor,
    GeminiStageUsageDiagnostics,
    GeminiUsageDiagnostics,
    ModelMetadata,
    VideoMetadata,
)
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.project_models import (
    StudioExecutionMode,
    StudioPeriodGoalkeepers,
    StudioProjectMode,
    StudioProjectPatchRequest,
)
from video_analyzer.studio.protocol_models import (
    GUEST,
    HOME,
    CapColor,
    ProtocolActionCode,
    ProtocolUnplacedRosterHint,
    TeamSide,
)

DRAFT_SCHEMA_VERSION: Literal["1.0"] = "1.0"

StudioEventSource = Literal["visual", "protocol", "protocol_mirrored"]
SOURCE_VISUAL: StudioEventSource = "visual"
SOURCE_PROTOCOL: StudioEventSource = "protocol"
SOURCE_PROTOCOL_MIRRORED: StudioEventSource = "protocol_mirrored"

StudioCapColorSource = Literal["protocol", "hint", "default_home_white"]


class StudioReviewReason(StrEnum):
    """Review reasons that only the dual-team analysis uses."""

    # Time of a protocol event
    PROTOCOL_TIME_INTERPOLATED = "PROTOCOL_TIME_INTERPOLATED"
    OUTSIDE_VIDEO_COVERAGE = "OUTSIDE_VIDEO_COVERAGE"
    PROTOCOL_CLOCK_UNREADABLE = "PROTOCOL_CLOCK_UNREADABLE"
    # Content of a protocol event
    PROTOCOL_ROW_NEEDS_REVIEW = "PROTOCOL_ROW_NEEDS_REVIEW"
    PROTOCOL_PLAYER_UNRESOLVED = "PROTOCOL_PLAYER_UNRESOLVED"
    MATCHES_UNPLACED_ROSTER_HINT = "MATCHES_UNPLACED_ROSTER_HINT"
    # The protocol tells who fouled. That somebody earned the foul is only assumed.
    PROTOCOL_EARNED_FOUL_DEFAULT = "PROTOCOL_EARNED_FOUL_DEFAULT"
    # Goalkeeper of the period
    GOALKEEPER_EXCLUDED_OR_DQ = "GOALKEEPER_EXCLUDED_OR_DQ"
    GOALKEEPER_NOT_IN_WATER = "GOALKEEPER_NOT_IN_WATER"
    # Players in the water
    NO_ACTIVE_PLAYERS = "NO_ACTIVE_PLAYERS"
    # The team of a visual event
    ACTING_TEAM_DERIVED_FROM_GOAL_SIDE = "ACTING_TEAM_DERIVED_FROM_GOAL_SIDE"
    ACTING_TEAM_UNCERTAIN = "ACTING_TEAM_UNCERTAIN"


# --------------------------------------------------------------------- requests


class StudioAnalyzeRequest(CamelCaseModel):
    """Payload accepted by ``POST /v1/studio/projects/{project_id}/analyze``."""

    model_config = ConfigDict(extra="forbid")

    # Without Pass 2 no player is recognized from the video, and no crops are kept.
    skip_pass2: bool = False
    # Only used without a protocol, which knows the cap colors itself.
    home_cap_color_hint: CapColor | None = None
    # Lets the analysis find goal events at the wrong end of the pool.
    period1_home_defended_side: GoalSide | None = None
    # "batch" halves the price of all Gemini requests, but their answers may take hours.
    execution_mode: StudioExecutionMode = "interactive"


class StudioReattributeRequest(CamelCaseModel):
    """Payload accepted by ``POST /v1/studio/projects/{project_id}/reattribute``.

    The fields present in the request are saved in the project first, exactly as
    ``PATCH /v1/studio/projects/{project_id}`` would.
    """

    model_config = ConfigDict(extra="forbid")

    presences: list[DraftPlayerPresence] = Field(default_factory=list)
    goalkeepers_by_period: dict[str, StudioPeriodGoalkeepers] = Field(default_factory=dict)
    home_captain_lineup_id: UUID | None = None
    guest_captain_lineup_id: UUID | None = None
    # Reads the saved crop sheets of unresolved events again; this calls the cap resolver.
    rescan_unresolved_crops: bool = False

    def project_patch(self) -> StudioProjectPatchRequest | None:
        """Return the project changes of the request, or ``None`` when it has none."""
        names = self.model_fields_set & StudioProjectPatchRequest.model_fields.keys()
        if not names:
            return None
        return StudioProjectPatchRequest(**{name: getattr(self, name) for name in names})


# --------------------------------------------------------------------- draft


class StudioCapColors(CamelCaseModel):
    """Cap colors that the analysis used to tell the teams apart."""

    home_cap_color: CapColor
    guest_cap_color: CapColor
    source: StudioCapColorSource

    def color_of(self, side: TeamSide) -> CapColor:
        """Return the cap color of the field players of a team."""
        return self.home_cap_color if side == HOME else self.guest_cap_color

    def side_of(self, color: CapColor) -> TeamSide:
        """Return the team whose field players wear this cap color."""
        return HOME if color == self.home_cap_color else GUEST


class StudioDraftEvent(BaseDraftEvent):
    """One event of one team, ready for the review and for publishing to TTA.

    An action that counts for both teams, such as a goal, yields one event per team; the two
    refer to each other through ``mirrored_event_id``.
    """

    team_side: TeamSide
    team_id: UUID
    is_team_event: bool = False
    source: StudioEventSource
    # Elapsed clean seconds in the period, taken from the protocol. TTA computes the clean time of
    # every other event when the match is published.
    normalized_match_time_sec: int | None = Field(default=None, ge=0)
    is_normalized_time_locked: bool = False
    # Goal that the event led to, if ``is_lead_to_goal``.
    leads_to_event_id: UUID | None = None
    cap_color: CapColor
    mirrored_event_id: UUID | None = None
    # Row and action code of the protocol event.
    protocol_row_index: int | None = Field(default=None, ge=0)
    action_code: ProtocolActionCode | None = None
    # Whether ``.../events/{event_id}/crop-sheet`` has an image.
    has_crop_sheet: bool = False
    has_retry_crop_sheet: bool = False


class StudioDraftTimeAnchor(DraftTimeAnchor):
    """Time anchor of the match; it applies to both teams."""

    stoppage_reason: StoppageReason | None = None


class OffCameraSubstitutionReason(StrEnum):
    """Why a player of a protocol event cannot have been in the water."""

    ON_BENCH = "ON_BENCH"
    EXCLUDED = "EXCLUDED"
    DISQUALIFIED = "DISQUALIFIED"


class OffCameraSubstitutionWarning(CamelCaseModel):
    """A protocol event of a player who, by the entered data, was not in the water.

    Usually the camera missed a substitution.
    """

    event_id: UUID
    team_side: TeamSide
    match_lineup_id: UUID
    cap_number: int = Field(ge=0)
    period_number: int = Field(ge=1)
    video_time_sec: float = Field(ge=0.0)
    action_code: ProtocolActionCode
    reason: OffCameraSubstitutionReason
    message: str


class VisualSubstitutionHintReason(StrEnum):
    """What in the video speaks for a substitution that nobody has entered."""

    VISUAL_CAP_ON_BENCH = "VISUAL_CAP_ON_BENCH"


class VisualSubstitutionHint(CamelCaseModel):
    """The video clearly shows a player who, by the entered data, was on the bench.

    It is only a hint: neither the event nor the presences are changed because of it.
    """

    event_id: UUID
    team_side: TeamSide
    match_lineup_id: UUID
    cap_number: int = Field(ge=0)
    period_number: int = Field(ge=1)
    video_time_sec: float = Field(ge=0.0)
    event_name: str
    cap_confidence: float = Field(ge=0.0, le=1.0)
    reason: VisualSubstitutionHintReason
    message: str


class StudioDraftDiagnostics(CamelCaseModel):
    """What the analysis counted, dropped and could not decide."""

    pass1_chunks_processed: int = 0
    # Chunks whose answer was left over from an analysis that had not finished.
    pass1_cached_chunks: int = 0
    pass1_raw_observation_count: int = 0
    physical_event_count: int = 0
    pass2_windows_processed: int = 0
    resolved_actor_count: int = 0
    unresolved_actor_count: int = 0
    # How the protocol events got their video time.
    protocol_matched_count: int = 0
    protocol_interpolated_count: int = 0
    protocol_outside_coverage_count: int = 0
    # Matched events that only a closer look at the video found.
    protocol_refined_count: int = 0
    # Goals seen in the video that the protocol does not know (#236).
    protocol_dropped_false_goals: int = 0
    # Exclusions, penalties, red cards and timeouts that the protocol does not know.
    protocol_dropped_visual_events: int = 0
    pruned_goal_stoppages: int = 0
    # Crop sheets that the last re-attribution read again.
    rescanned_crop_count: int = 0
    warnings: list[str] = Field(default_factory=list)
    # Warnings of the last attribution; every re-attribution replaces them.
    attribution_warnings: list[str] = Field(default_factory=list)
    timings_sec: dict[str, float] = Field(default_factory=dict)
    gemini_usage: GeminiUsageDiagnostics = Field(default_factory=GeminiUsageDiagnostics)
    # What ``gemini_usage.pass2`` adds up: Pass 2 and every rescan, each with its own model and at
    # its own price. The settings may change in between.
    pass2_runs: list[GeminiStageUsageDiagnostics] = Field(default_factory=list)

    def with_attribution(self, events: Sequence[StudioDraftEvent], warnings: list[str]) -> Self:
        """Return a copy that tells the result of a new attribution."""
        players = [event for event in events if not event.is_team_event]
        resolved = sum(event.match_lineup_id is not None for event in players)
        return self.model_copy(
            update={
                "resolved_actor_count": resolved,
                "unresolved_actor_count": len(players) - resolved,
                "attribution_warnings": warnings,
            }
        )


class StudioAnalysisDraft(CamelCaseModel):
    """Result of the dual-team analysis, as stored in ``studio_draft.json``."""

    schema_version: Literal["1.0"] = DRAFT_SCHEMA_VERSION
    # Identifies the analysis run; every re-attribution increments the revision.
    draft_id: UUID
    revision: int = Field(default=1, ge=1)
    project_id: UUID
    match_id: UUID
    created_at: datetime
    updated_at: datetime
    mode: StudioProjectMode
    single_team_side: TeamSide | None = None
    home_team_id: UUID
    guest_team_id: UUID
    cap_colors: StudioCapColors
    # Review video that was analysed; unknown for older drafts and videos.
    stitch_id: UUID | None = None
    video_metadata: VideoMetadata
    model_metadata: ModelMetadata
    # Chronological events of both teams, or of ``single_team_side`` only.
    events: list[StudioDraftEvent] = Field(default_factory=list)
    time_anchors: list[StudioDraftTimeAnchor] = Field(default_factory=list)
    off_camera_substitution_warnings: list[OffCameraSubstitutionWarning] = Field(
        default_factory=list
    )
    # Players seen in the water who are on the bench by the entered presences.
    visual_substitution_hints: list[VisualSubstitutionHint] = Field(default_factory=list)
    # Roster fouls of the protocol without a row; the reviewer has to find them.
    unplaced_roster_hints: list[ProtocolUnplacedRosterHint] = Field(default_factory=list)
    diagnostics: StudioDraftDiagnostics = Field(default_factory=StudioDraftDiagnostics)


class StudioDraftVersion(CamelCaseModel):
    """Tells which draft a file holds, and which revision of it, without a look at its events."""

    draft_id: UUID
    revision: int = Field(ge=1)


# --------------------------------------------------------------------- evidence


class StudioActorEvidence(CamelCaseModel):
    """How well the tracked player matched the event."""

    match_score: float
    team_class: TeamClass
    runner_up_margin: float | None = None
    has_ball_evidence: bool | None = None


class StudioCapReading(CamelCaseModel):
    """Another cap reading of a crop sheet, made for certain players only."""

    # Caps that the resolver could choose from. The answer says nothing about other caps.
    allowed_caps: list[int]
    observed_cap_color: str | None = None
    raw_response: dict[str, Any]
    # Model that gave the answer; older readings do not tell it.
    model_name: str | None = None


class StudioEventEvidence(CamelCaseModel):
    """Everything besides the roster that decides which player an event belongs to.

    The review state and the lineup entry of the draft event are always derived from it, so a
    re-attribution never depends on the result of an earlier one.
    """

    event_id: UUID
    # Doubts about the event itself, whoever performed it.
    event_needs_review: bool = False
    event_review_reasons: list[str] = Field(default_factory=list)
    # Player named by the protocol; no re-attribution may change it.
    protocol_lineup_id: UUID | None = None
    # Players whose roster fouls without a protocol row this visual foul may be.
    hinted_lineup_ids: list[UUID] = Field(default_factory=list)
    # When the box of the player was seen, if not at the time of the event.
    actor_time_sec: float | None = None
    # Where the action happened, and which goals the team attacked and defended.
    goal_side: GoalSide | None = None
    attack_direction: AttackDirection = ATTACK_DIRECTION_UNKNOWN
    defended_side: GoalSide | None = None
    # Another event of the team is so close that the players may be mixed up.
    conflicting_event_nearby: bool = False
    # Pass 2; the defaults describe an event that Pass 2 never looked at.
    has_spatial_hint: bool = False
    actor_match_tied: bool = False
    cap_ambiguous: bool = False
    failure_reason: str | None = None
    shot_direction_inconsistent: bool = False
    assist_same_as_scorer: bool = False
    is_color_retry: bool = False
    actor: StudioActorEvidence | None = None
    # Cap reading of the analysis, which had the whole lineup to choose from.
    observed_cap_color: str | None = None
    raw_response: dict[str, Any] | None = None
    # Latest reading of a re-attribution, which only had the players in the water.
    rescan: StudioCapReading | None = None


class StudioAnalysisEvidence(CamelCaseModel):
    """Evidence of all events of one draft.

    Every revision of a draft has a file of its own:
    ``analysis_evidence.<draftId>.r<revision>.json``.
    """

    schema_version: Literal["1.0"] = DRAFT_SCHEMA_VERSION
    draft_id: UUID
    events: list[StudioEventEvidence] = Field(default_factory=list)
