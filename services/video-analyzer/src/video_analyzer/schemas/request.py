"""Request and match-snapshot schemas accepted by the analyzer API and CLI."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from video_analyzer.schemas.draft import CamelCaseModel, FoulImpact, PossessionChange
from video_analyzer.sport.ids import EventDefinitionId, PositionId, SportId


class VideoSource(CamelCaseModel):
    """Video input location supplied by the caller (.NET backend or local CLI)."""

    kind: Literal["local_path", "presigned_url"]
    uri: str | None = None
    local_path: str | None = None

    @model_validator(mode="after")
    def _validate_location(self) -> VideoSource:
        if self.kind == "local_path" and not self.local_path:
            raise ValueError("localPath is required when videoSource.kind is 'local_path'.")
        if self.kind == "presigned_url" and not self.uri:
            raise ValueError("uri is required when videoSource.kind is 'presigned_url'.")
        return self


class SportSnapshot(CamelCaseModel):
    """Sport metadata from public.sports (``id`` is the canonical identity)."""

    id: SportId
    name: str
    short_name: str


class SportConfigurationSnapshot(CamelCaseModel):
    """Actual match rule profile resolved through the tournament sport configuration.

    ``playground`` and ``shotMap`` are raw SVG markup kept for future coordinate mapping.
    They are never injected into VLM prompts.
    """

    id: UUID
    uses_clean_time: bool = True
    periods_count: int = Field(ge=1)
    period_duration_minutes: int = Field(ge=1)
    field_size: str = ""
    roster_limit: int = Field(default=1, ge=1)
    lineup_limit: int = Field(ge=1)
    active_players_limit: int = Field(ge=1)
    field_length: float = Field(gt=0.0)
    field_width: float = Field(gt=0.0)
    max_personal_fouls: int | None = Field(default=None, ge=1)
    playground: str = ""
    shot_map: str | None = None


class MatchInfoSnapshot(CamelCaseModel):
    """Match and tournament context of the snapshot."""

    id: UUID
    tournament_id: UUID
    tournament_name: str
    scheduled_at: datetime
    match_number: str | None = None
    venue: str | None = None
    temperature: float | None = None
    home_score: int | None = None
    guest_score: int | None = None
    review_video_url: str | None = None


class TeamRef(CamelCaseModel):
    """Compact team reference."""

    id: UUID
    name: str


class TeamsSnapshot(CamelCaseModel):
    """Participating teams, identifying the tracked team and its opponent."""

    home: TeamRef
    guest: TeamRef
    tracked: TeamRef
    opponent: TeamRef


class StudioTeamsSnapshot(CamelCaseModel):
    """Participating teams of a dual-team studio snapshot (no tracked perspective)."""

    home: TeamRef
    guest: TeamRef


class LineupEntry(CamelCaseModel):
    """Team lineup entry from public.matchlineups (``id`` is the matchLineupId)."""

    id: UUID
    player_roster_id: UUID
    first_name: str
    last_name: str
    number: int = Field(ge=0)
    position_id: PositionId
    position_name: str
    position_short_name: str
    # Whether the database marks the position as the goalkeeper of the sport. Older snapshots
    # omit the field; then the sport profile decides (``SportProfile.is_goalkeeper_entry``).
    is_goalkeeper: bool | None = None


_FOUL_IMPACT_BY_NUMBER: dict[int, FoulImpact] = {
    0: FoulImpact.NONE,
    1: FoulImpact.PERSONAL_FOUL,
    2: FoulImpact.DISQUALIFICATION_WITH_SUB,
    3: FoulImpact.DISQUALIFICATION_NO_SUB,
}
_POSSESSION_CHANGE_BY_NUMBER: dict[int, PossessionChange] = {
    0: PossessionChange.NONE,
    1: PossessionChange.GAINED,
    2: PossessionChange.LOST,
}


def _enum_member(value: object, members: Mapping[int, object]) -> object:
    """Turn the numeric value of a .NET enum into its member; anything else stays as it is."""
    if isinstance(value, int) and not isinstance(value, bool):
        return members.get(value, value)
    return value


class EventDefinitionSnapshot(CamelCaseModel):
    """Active system-level event definition as exposed by the .NET snapshot.

    The contract carries no owner field; system-only membership is enforced on intake against
    the sport profile allowlist (see :func:`video_analyzer.sport.context.ensure_system_snapshot`).
    """

    id: EventDefinitionId
    name: str
    short_name: str
    is_positive: bool
    is_shot: bool = False
    score: int = Field(default=0, ge=0)
    foul_impact: FoulImpact = FoulImpact.NONE
    penalty_duration_seconds: int | None = Field(default=None, ge=1)
    # Team-level event (e.g. a timeout); older snapshots omit the field.
    is_team_event: bool = False
    # Which team has the ball afterwards, and whether the event is an own goal that counts for
    # the opponent; older snapshots omit both fields.
    possession_change: PossessionChange = PossessionChange.NONE
    is_own_goal: bool = False

    @field_validator("foul_impact", mode="before")
    @classmethod
    def _coerce_numeric_foul_impact(cls, value: object) -> object:
        """Accept the numeric ``FoulImpact`` enum value (0..3) emitted by .NET."""
        return _enum_member(value, _FOUL_IMPACT_BY_NUMBER)

    @field_validator("possession_change", mode="before")
    @classmethod
    def _coerce_numeric_possession_change(cls, value: object) -> object:
        """Accept the numeric ``PossessionChange`` enum value (0..2) of the database."""
        return _enum_member(value, _POSSESSION_CHANGE_BY_NUMBER)


class EventDefinitionPairSnapshot(CamelCaseModel):
    """Two event definitions that describe one action from the view of both teams.

    The pair is unordered: which definition is the first one does not tell which team acted.
    """

    first_event_definition_id: EventDefinitionId
    second_event_definition_id: EventDefinitionId
    # Both events share one place on the field, mirrored for the other team.
    sync_field_mirrored: bool = False
    # Both events share one place on the shot map, copied unchanged.
    sync_shot_location: bool = False
    # Events without a link belong together when they are close in time.
    infer_by_proximity: bool = False


def _require_unique_event_definitions(definitions: Sequence[EventDefinitionSnapshot]) -> None:
    """Reject a snapshot catalog that lists one event definition id twice."""
    definition_ids = [item.id for item in definitions]
    if len(definition_ids) != len(set(definition_ids)):
        raise ValueError("eventDefinitions must have unique id values.")


class MatchSnapshot(CamelCaseModel):
    """Immutable database-backed match snapshot, identical to the .NET ``analysis-snapshot``.

    An empty ``lineup`` parses cleanly; it is rejected at the analysis boundary
    (:class:`AnalyzeJobRequest`) so inspection and tooling can still load such snapshots.
    """

    match: MatchInfoSnapshot
    teams: TeamsSnapshot
    sport: SportSnapshot
    sport_configuration: SportConfigurationSnapshot
    lineup: list[LineupEntry] = Field(default_factory=list)
    event_definitions: list[EventDefinitionSnapshot] = Field(min_length=1)
    event_definition_pairs: list[EventDefinitionPairSnapshot] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_event_definitions(self) -> MatchSnapshot:
        _require_unique_event_definitions(self.event_definitions)
        return self


class MatchStudioSnapshot(CamelCaseModel):
    """Immutable dual-team match snapshot, identical to the .NET ``studio-snapshot``.

    Either lineup may be empty: Match Studio also supports matches where only one team has a
    lineup in TTA (single-team mode).
    """

    match: MatchInfoSnapshot
    teams: StudioTeamsSnapshot
    sport: SportSnapshot
    sport_configuration: SportConfigurationSnapshot
    home_lineup: list[LineupEntry] = Field(default_factory=list)
    guest_lineup: list[LineupEntry] = Field(default_factory=list)
    event_definitions: list[EventDefinitionSnapshot] = Field(min_length=1)
    event_definition_pairs: list[EventDefinitionPairSnapshot] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_unique_event_definitions(self) -> MatchStudioSnapshot:
        _require_unique_event_definitions(self.event_definitions)
        return self


MIN_POOL_ROI_POINTS = 3
"""A pool polygon needs at least a triangle."""


class FinalScoreHint(CamelCaseModel):
    """Final score of the match as goals of the tracked team and of its opponent."""

    tracked: int = Field(ge=0)
    opponent: int = Field(ge=0)


class RuntimeHints(CamelCaseModel):
    """Optional visual hints supplied per job or CLI run, separate from the DB snapshot."""

    tracked_cap_color_hint: str | None = None
    opponent_cap_color_hint: str | None = None
    # Goal the tracked team defends in period 1. When provided it is authoritative for the
    # match orientation; the sport's end-swap rule derives every later period from it.
    period1_defended_side: Literal["left", "right"] | None = None
    # Cap number of the goalkeeper who starts the match. With several goalkeepers in the lineup
    # it ranks that goalkeeper first among the candidates of conceded goals and saves and
    # resolves it, but those events still need review (STARTING_GOALKEEPER_ASSUMED). Must match
    # a goalkeeper lineup entry.
    starting_goalkeeper_cap_number: int | None = Field(default=None, ge=0)
    # Normalized pool polygon ``[[x, y], ...]`` (fractions of the frame width and height). When
    # given it replaces the Pass 2 water-color mask (#204); only meaningful for a fixed camera.
    pool_roi: list[tuple[float, float]] | None = None
    # Known final score. It is only a review gate (#236): when more goals of one team are detected
    # than it allows, those goals are sent to review (FINAL_SCORE_MISMATCH); none is ever dropped.
    final_score: FinalScoreHint | None = None

    @field_validator("pool_roi")
    @classmethod
    def _validate_pool_roi(
        cls, value: list[tuple[float, float]] | None
    ) -> list[tuple[float, float]] | None:
        if value is None:
            return None
        if len(value) < MIN_POOL_ROI_POINTS:
            raise ValueError(f"poolRoi needs at least {MIN_POOL_ROI_POINTS} points.")
        if not all(0.0 <= coordinate <= 1.0 for point in value for coordinate in point):
            raise ValueError("poolRoi coordinates must be fractions within [0, 1].")
        return value


class AnalysisOptions(CamelCaseModel):
    """Tunable parameters for Pass 1 chunking and Pass 2 4K window inspection."""

    pass1_chunk_duration_sec: int = Field(default=120, ge=15, le=600)
    pass1_overlap_sec: int = Field(default=15, ge=0, le=120)
    pass1_target_height: int = Field(default=720, ge=240, le=1080)
    # Mezzanine frame rate. Pass 1 sends VideoMetadata(fps=mezzanine_fps) with every chunk, so
    # Gemini samples both the Pass 1 chunks and the verifier clips at the mezzanine frame rate
    # (Pass 1 video tokens grow with it) instead of its own 1 fps default.
    mezzanine_fps: float = Field(default=4.0, gt=0.0, le=15.0)
    pass2_window_half_sec: float = Field(default=2.5, ge=1.0, le=15.0)
    pass2_sample_fps: float = Field(default=4.0, gt=0.0, le=30.0)
    pass2_max_crops_per_track: int = Field(default=6, ge=1, le=12)
    min_event_confidence: float = Field(default=0.65, ge=0.0, le=1.0)
    # Calibrated in #209 on gemini-3.8-flash + strict prompt: 6/6 = 100% precision at >= 0.80 and
    # 9/9 at >= 0.70; the only two wrong readings of the whole match were at 0.52.
    min_cap_confidence: float = Field(default=0.80, ge=0.0, le=1.0)
    generate_player_presences: bool = False
    skip_pass2: bool = False

    @model_validator(mode="after")
    def _validate_overlap(self) -> AnalysisOptions:
        if self.pass1_overlap_sec >= self.pass1_chunk_duration_sec:
            raise ValueError("pass1OverlapSec must be smaller than pass1ChunkDurationSec.")
        return self


class AnalyzeJobRequest(CamelCaseModel):
    """Payload accepted by POST /v1/analysis/jobs."""

    job_id: UUID
    match_id: UUID
    tracked_team_id: UUID
    video_source: VideoSource
    video_start_utc: datetime | None = None
    callback_url: str | None = None
    match_snapshot: MatchSnapshot
    runtime_hints: RuntimeHints = Field(default_factory=RuntimeHints)
    analysis_options: AnalysisOptions = Field(default_factory=AnalysisOptions)

    @model_validator(mode="after")
    def _validate_tracked_team_consistency(self) -> AnalyzeJobRequest:
        if self.tracked_team_id != self.match_snapshot.teams.tracked.id:
            raise ValueError("trackedTeamId must match matchSnapshot.teams.tracked.id.")
        return self

    @model_validator(mode="after")
    def _validate_system_catalog(self) -> AnalyzeJobRequest:
        """Reject unknown sports and custom (non-system) event definitions with a 422."""
        # Imported lazily: the sport context module depends on these request schemas.
        from video_analyzer.sport.context import ensure_system_snapshot

        ensure_system_snapshot(self.match_snapshot)
        return self

    @model_validator(mode="after")
    def _validate_starting_goalkeeper_hint(self) -> AnalyzeJobRequest:
        """Reject a starting-goalkeeper cap that matches no goalkeeper lineup entry."""
        # Imported lazily: the sport context module depends on these request schemas.
        from video_analyzer.sport.context import ensure_starting_goalkeeper_hint

        ensure_starting_goalkeeper_hint(self.match_snapshot, self.runtime_hints)
        return self

    @model_validator(mode="after")
    def _validate_lineup_present(self) -> AnalyzeJobRequest:
        if not self.match_snapshot.lineup:
            raise ValueError(
                "matchSnapshot.lineup must contain at least one entry for the tracked team; "
                "analysis cannot resolve players without a lineup."
            )
        return self
