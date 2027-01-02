"""Schemas of a Match Studio project: clips, segment map, job states, project and summary."""

from __future__ import annotations

import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import AfterValidator, ConfigDict, Field, field_validator, model_validator

from video_analyzer.schemas.draft import CamelCaseModel, DraftPlayerPresence
from video_analyzer.schemas.request import LineupEntry, MatchStudioSnapshot
from video_analyzer.sport.context import ensure_system_snapshot
from video_analyzer.studio.errors import StudioTimeRangeError
from video_analyzer.studio.protocol_models import (
    GUEST,
    HOME,
    CapColor,
    ProtocolParseResponse,
    ProtocolUnplacedRosterHint,
    TeamSide,
)
from video_analyzer.studio.reentry_models import ReentryActivityHint, StudioReentryZone

PROJECT_SCHEMA_VERSION: Literal["1.1"] = "1.1"
BATCH_MODE: StudioExecutionMode = "batch"

StudioProjectMode = Literal["dual_team", "single_team"]
StudioExecutionMode = Literal["interactive", "batch"]
DUAL_TEAM: StudioProjectMode = "dual_team"
SINGLE_TEAM: StudioProjectMode = "single_team"

StudioJobStatus = Literal["not_started", "queued", "processing", "completed", "failed", "cancelled"]
ACTIVE_JOB_STATUSES: frozenset[StudioJobStatus] = frozenset({"queued", "processing"})

NormalizedBox = tuple[float, float, float, float]
"""``(x0, y0, x1, y1)`` as fractions of the frame width and height."""
FULL_FRAME: NormalizedBox = (0.0, 0.0, 1.0, 1.0)

_PERIOD_KEY_PATTERN = re.compile(r"[1-9]\d*", re.ASCII)


class StudioClipProbe(CamelCaseModel):
    """Technical metadata of a video file, as measured by ffprobe."""

    duration_sec: float = Field(gt=0.0)
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    fps: float = Field(gt=0.0)
    has_audio: bool
    codec_name: str
    video_stream_index: int | None = None
    rotation_deg: int = 0
    # HDR sources report ``arib-std-b67`` (HLG) or ``smpte2084`` (PQ).
    color_transfer: str | None = None


class StudioPeriodClip(CamelCaseModel):
    """One source video file and its place in the match."""

    clip_id: UUID = Field(default_factory=uuid4)
    period_number: int = Field(ge=1)
    order_in_period: int = Field(ge=0)
    local_path: str = Field(min_length=1)
    # Filled in by the stitcher.
    probe: StudioClipProbe | None = None

    @field_validator("local_path")
    @classmethod
    def _reject_blank_path(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("localPath must not be blank.")
        return value

    @property
    def position(self) -> tuple[int, int]:
        """Canonical sort key: period first, then the order inside the period."""
        return self.period_number, self.order_in_period


class StudioPeriodGoalkeepers(CamelCaseModel):
    """Goalkeepers who start a period, as matchLineupIds."""

    home_goalkeeper_lineup_id: UUID | None = None
    guest_goalkeeper_lineup_id: UUID | None = None


class DismissedRosterHint(CamelCaseModel):
    """A roster foul without a protocol row that the user calls an error of the secretary."""

    cap_color: CapColor
    cap_number: int = Field(ge=1)
    reason: str | None = None

    @property
    def player(self) -> tuple[CapColor, int]:
        """The player whose roster fouls the hint is about."""
        return self.cap_color, self.cap_number


def _unique_dismissals(hints: list[DismissedRosterHint]) -> list[DismissedRosterHint]:
    """Keep the last entry of every player, in the order of the caps."""
    by_player = {hint.player: hint for hint in hints}
    return [by_player[player] for player in sorted(by_player)]


DismissedRosterHints = Annotated[list[DismissedRosterHint], AfterValidator(_unique_dismissals)]


class StudioSegmentEntry(CamelCaseModel):
    """Where one source clip sits in the stitched review video."""

    segment_index: int = Field(ge=0)
    clip_id: UUID
    period_number: int = Field(ge=1)
    order_in_period: int = Field(ge=0)
    source_path: str = Field(min_length=1)
    source_duration_sec: float = Field(gt=0.0)
    source_width: int = Field(ge=1)
    source_height: int = Field(ge=1)
    source_fps: float = Field(gt=0.0)
    source_video_stream_index: int | None = None
    source_color_transfer: str | None = None
    stitched_start_sec: float = Field(ge=0.0)
    stitched_end_sec: float = Field(gt=0.0)
    # The clip inside the review frame; smaller than the frame only with black bars.
    content_box_normalized: NormalizedBox = FULL_FRAME

    @model_validator(mode="after")
    def _validate_ranges(self) -> StudioSegmentEntry:
        if self.stitched_end_sec <= self.stitched_start_sec:
            raise ValueError("stitchedEndSec must be greater than stitchedStartSec.")
        x0, y0, x1, y1 = self.content_box_normalized
        if not (0.0 <= x0 < x1 <= 1.0 and 0.0 <= y0 < y1 <= 1.0):
            raise ValueError("contentBoxNormalized must be a non-empty box inside the frame.")
        return self


class StudioSegmentMap(CamelCaseModel):
    """Maps the time of the stitched review video to source clips."""

    total_duration_sec: float = Field(gt=0.0)
    review_width: int = Field(ge=2)
    review_height: int = Field(ge=2)
    review_fps: float = Field(gt=0.0)
    segments: list[StudioSegmentEntry] = Field(min_length=1)

    def resolve(self, video_time_sec: float) -> tuple[StudioSegmentEntry, float]:
        """Return the segment shown at a review time and the matching offset in its source clip.

        A time on the border of two segments belongs to the later one. Inside the last review
        frame of a segment the offset stays at the start of that frame, so it always points at a
        frame that exists; this includes a time equal to the total duration.

        Args:
            video_time_sec: Time in the stitched review video.

        Raises:
            StudioTimeRangeError: The time is negative, not a number or after the end of the video.
        """
        if not 0.0 <= video_time_sec <= self.total_duration_sec:
            raise StudioTimeRangeError(
                f"videoTimeSec must be between 0 and {self.total_duration_sec:.3f}, "
                f"got {video_time_sec}."
            )
        starts = [segment.stitched_start_sec for segment in self.segments]
        segment = self.segments[max(0, bisect_right(starts, video_time_sec) - 1)]
        segment_duration = segment.stitched_end_sec - segment.stitched_start_sec
        last_frame_sec = max(0.0, segment_duration - 1.0 / self.review_fps)
        offset = max(0.0, video_time_sec - segment.stitched_start_sec)
        return segment, min(offset, last_frame_sec)


class StudioJobState(CamelCaseModel):
    """Progress of a background job of a project."""

    status: StudioJobStatus = "not_started"
    stage: str | None = None
    progress_percent: int = Field(default=0, ge=0, le=100)
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @property
    def is_active(self) -> bool:
        """Whether the job is waiting or running."""
        return self.status in ACTIVE_JOB_STATUSES


class StudioStitchState(StudioJobState):
    """Progress and result of stitching the period clips into one review video.

    While a new stitch runs, and after it fails or is cancelled, the review video, its probe and
    its segment map still describe the last successful stitch, which stays playable.
    """

    # Tells this review video from every other one of the project; unknown for older videos.
    stitch_id: UUID | None = None
    # ``match_review_1080p.mp4``, or a unique name while a player keeps the previous video open.
    review_video_filename: str | None = None
    review_video_probe: StudioClipProbe | None = None
    segment_map: StudioSegmentMap | None = None
    # The clips changed after the review video was made.
    is_stale: bool = False


class StudioAnalysisState(StudioJobState):
    """Progress of the dual-team analysis.

    While a new analysis runs, and after it fails or is cancelled, the draft of the last
    successful analysis stays available.
    """

    has_draft: bool = False
    # The review video, the protocol or the match data changed after the draft was made.
    is_stale: bool = False
    # How the last analysis asks Gemini; unknown for projects of an older version.
    execution_mode: StudioExecutionMode | None = None
    # The Gemini batch job that the analysis waits for, or the last one of a failed analysis.
    batch_job_name: str | None = None
    batch_job_state: str | None = None
    batch_stage: str | None = None
    batch_submitted_at: datetime | None = None
    batch_last_polled_at: datetime | None = None

    @property
    def is_active_batch(self) -> bool:
        """Whether an analysis is active that asks Gemini through batch jobs."""
        return self.is_active and self.execution_mode == BATCH_MODE


class StudioProjectContent(CamelCaseModel):
    """Project data supplied by the user, validated against the match snapshot."""

    studio_snapshot: MatchStudioSnapshot
    # Derived from the lineups when omitted.
    mode: StudioProjectMode | None = None
    single_team_side: TeamSide | None = None
    period_clips: list[StudioPeriodClip] = Field(default_factory=list)
    protocol: ProtocolParseResponse | None = None
    # Keys are period numbers ("1", "2", ...).
    goalkeepers_by_period: dict[str, StudioPeriodGoalkeepers] = Field(default_factory=dict)
    # A timeout belongs to the team, but TTA stores it with a player. The captain is that player
    # when no goalkeeper is in the water.
    home_captain_lineup_id: UUID | None = None
    guest_captain_lineup_id: UUID | None = None
    presences: list[DraftPlayerPresence] = Field(default_factory=list)
    dismissed_roster_hints: DismissedRosterHints = Field(default_factory=list)
    notes: str | None = None

    @field_validator("period_clips")
    @classmethod
    def _sort_unique_clips(cls, clips: list[StudioPeriodClip]) -> list[StudioPeriodClip]:
        _require_unique((clip.clip_id for clip in clips), "clipId")
        _require_unique((clip.position for clip in clips), "(periodNumber, orderInPeriod)")
        return sorted(clips, key=lambda clip: clip.position)

    @field_validator("goalkeepers_by_period")
    @classmethod
    def _require_period_keys(
        cls, goalkeepers: dict[str, StudioPeriodGoalkeepers]
    ) -> dict[str, StudioPeriodGoalkeepers]:
        invalid = [key for key in goalkeepers if not _PERIOD_KEY_PATTERN.fullmatch(key)]
        if invalid:
            raise ValueError(f"goalkeepersByPeriod keys must be period numbers, got {invalid}.")
        return goalkeepers

    @property
    def open_roster_hints(self) -> list[ProtocolUnplacedRosterHint]:
        """Roster fouls without a protocol row, apart from those that the user has dismissed."""
        if self.protocol is None:
            return []
        dismissed = {hint.player for hint in self.dismissed_roster_hints}
        return [
            hint
            for hint in self.protocol.unplaced_roster_hints
            if (hint.cap_color, hint.cap_number) not in dismissed
        ]

    @model_validator(mode="after")
    def _validate_against_snapshot(self) -> StudioProjectContent:
        snapshot = self.studio_snapshot
        ensure_system_snapshot(snapshot)
        self.mode, self.single_team_side = _resolve_mode(snapshot, self.mode, self.single_team_side)
        if self.protocol is not None and self.protocol.match_id != snapshot.match.id:
            raise ValueError("protocol.matchId does not belong to the match of the project.")
        _validate_lineup_references(self)
        return self


class StudioProjectCreateRequest(StudioProjectContent):
    """Payload accepted by ``POST /v1/studio/projects``."""

    model_config = ConfigDict(extra="forbid")


class StudioProjectPatchRequest(CamelCaseModel):
    """Payload accepted by ``PATCH /v1/studio/projects/{project_id}``.

    Only the fields present in the request change. An explicit ``null`` clears ``protocol``,
    ``notes``, ``singleTeamSide`` and the captains. The merged project is validated as a whole.
    """

    model_config = ConfigDict(extra="forbid")

    studio_snapshot: MatchStudioSnapshot | None = None
    mode: StudioProjectMode | None = None
    single_team_side: TeamSide | None = None
    period_clips: list[StudioPeriodClip] = Field(default_factory=list)
    protocol: ProtocolParseResponse | None = None
    goalkeepers_by_period: dict[str, StudioPeriodGoalkeepers] = Field(default_factory=dict)
    home_captain_lineup_id: UUID | None = None
    guest_captain_lineup_id: UUID | None = None
    presences: list[DraftPlayerPresence] = Field(default_factory=list)
    dismissed_roster_hints: DismissedRosterHints = Field(default_factory=list)
    reentry_zones: list[StudioReentryZone] = Field(default_factory=list)
    notes: str | None = None


class StudioProject(StudioProjectContent):
    """A Match Studio project as persisted on disk and returned by the API.

    Version 1.1 added the captains and ``analysisState``. A service that only knows version 1.0
    refuses such a project; it would drop the new fields with the next change.
    """

    schema_version: Literal["1.0", "1.1"] = PROJECT_SCHEMA_VERSION
    project_id: UUID
    match_id: UUID
    created_at: datetime
    updated_at: datetime
    mode: StudioProjectMode
    stitch_state: StudioStitchState = Field(default_factory=StudioStitchState)
    analysis_state: StudioAnalysisState = Field(default_factory=StudioAnalysisState)
    reentry_zones: list[StudioReentryZone] = Field(default_factory=list)
    # What the last saved scan of the current review video has found in the zones.
    reentry_activity_hints: list[ReentryActivityHint] = Field(default_factory=list)

    @field_validator("schema_version")
    @classmethod
    def _upgrade_version(cls, _: str) -> str:
        """Every older version lacks only optional fields, so the next change saves the new one."""
        return PROJECT_SCHEMA_VERSION

    @model_validator(mode="after")
    def _validate_match_id(self) -> StudioProject:
        if self.match_id != self.studio_snapshot.match.id:
            raise ValueError("studioSnapshot belongs to another match than the project.")
        return self

    @property
    def source_paths(self) -> frozenset[str]:
        """Paths of all original videos that the project needs.

        Besides the clips these are the files behind the review video, which stay in use until the
        next stitch even if the clips have changed.
        """
        segment_map = self.stitch_state.segment_map
        segments = segment_map.segments if segment_map is not None else []
        return frozenset(
            [clip.local_path for clip in self.period_clips]
            + [segment.source_path for segment in segments]
        )

    def with_stitch(self, **changes: object) -> StudioProject:
        """Return a copy with updated fields of the stitch state."""
        return self.model_copy(
            update={"stitch_state": self.stitch_state.model_copy(update=changes)}
        )

    def with_analysis(self, **changes: object) -> StudioProject:
        """Return a copy with updated fields of the analysis state."""
        return self.model_copy(
            update={"analysis_state": self.analysis_state.model_copy(update=changes)}
        )


class StudioProjectSummary(CamelCaseModel):
    """Compact project listing entry without SVG markup, lineups and protocol rows."""

    project_id: UUID
    match_id: UUID
    match_number: str | None
    tournament_name: str
    scheduled_at: datetime
    home_team_id: UUID
    home_team_name: str
    guest_team_id: UUID
    guest_team_name: str
    mode: StudioProjectMode
    single_team_side: TeamSide | None
    created_at: datetime
    updated_at: datetime
    clip_count: int
    has_protocol: bool
    stitch_status: StudioJobStatus
    stitch_progress_percent: int
    total_duration_sec: float | None
    # The review video is older than the clips.
    is_stale: bool
    analysis_status: StudioJobStatus
    analysis_progress_percent: int
    has_draft: bool

    @classmethod
    def from_project(cls, project: StudioProject) -> StudioProjectSummary:
        """Project the full document to its listing entry."""
        match, teams = project.studio_snapshot.match, project.studio_snapshot.teams
        stitch, analysis = project.stitch_state, project.analysis_state
        return cls(
            project_id=project.project_id,
            match_id=project.match_id,
            match_number=match.match_number,
            tournament_name=match.tournament_name,
            scheduled_at=match.scheduled_at,
            home_team_id=teams.home.id,
            home_team_name=teams.home.name,
            guest_team_id=teams.guest.id,
            guest_team_name=teams.guest.name,
            mode=project.mode,
            single_team_side=project.single_team_side,
            created_at=project.created_at,
            updated_at=project.updated_at,
            clip_count=len(project.period_clips),
            has_protocol=project.protocol is not None,
            stitch_status=stitch.status,
            stitch_progress_percent=stitch.progress_percent,
            total_duration_sec=stitch.segment_map.total_duration_sec
            if stitch.segment_map
            else None,
            is_stale=stitch.is_stale,
            analysis_status=analysis.status,
            analysis_progress_percent=analysis.progress_percent,
            has_draft=analysis.has_draft,
        )


def _require_unique(values: Iterable[object], label: str) -> None:
    listed = list(values)
    if len(listed) != len(set(listed)):
        raise ValueError(f"periodClips must have unique {label} values.")


def _resolve_mode(
    snapshot: MatchStudioSnapshot,
    mode: StudioProjectMode | None,
    single_team_side: TeamSide | None,
) -> tuple[StudioProjectMode, TeamSide | None]:
    """Derive the omitted team mode, or check the given one, against the non-empty lineups."""
    lineups: dict[TeamSide, list[LineupEntry]] = {
        HOME: snapshot.home_lineup,
        GUEST: snapshot.guest_lineup,
    }
    available = [side for side, lineup in lineups.items() if lineup]
    if not available:
        raise ValueError("studioSnapshot needs a lineup of at least one team.")
    if mode is None:
        is_single = single_team_side is not None or len(available) == 1
        mode = SINGLE_TEAM if is_single else DUAL_TEAM
    if mode == DUAL_TEAM:
        _check_dual_team(available, single_team_side)
        return mode, None
    return mode, _resolve_single_side(available, single_team_side)


def _check_dual_team(available: list[TeamSide], single_team_side: TeamSide | None) -> None:
    if len(available) < 2:
        raise ValueError("dual_team mode needs the lineups of both teams.")
    if single_team_side is not None:
        raise ValueError("singleTeamSide is only allowed in single_team mode.")


def _resolve_single_side(available: list[TeamSide], side: TeamSide | None) -> TeamSide:
    if side is None:
        if len(available) > 1:
            raise ValueError("singleTeamSide is required when both teams have a lineup.")
        (side,) = available
    elif side not in available:
        raise ValueError(f"singleTeamSide is '{side}', but that team has no lineup.")
    return side


def _validate_lineup_references(content: StudioProjectContent) -> None:
    """Every goalkeeper and captain must be in the lineup of the right team."""
    snapshot = content.studio_snapshot
    lineup_ids: dict[TeamSide, set[UUID]] = {
        HOME: {entry.id for entry in snapshot.home_lineup},
        GUEST: {entry.id for entry in snapshot.guest_lineup},
    }
    for field, side, lineup_id in _lineup_references(content):
        if lineup_id is not None and lineup_id not in lineup_ids[side]:
            raise ValueError(f"{field}: {lineup_id} is not in the {side} lineup.")


def _lineup_references(
    content: StudioProjectContent,
) -> Iterator[tuple[str, TeamSide, UUID | None]]:
    """Yield the name, the team and the value of every field that refers to a player."""
    for period, goalkeepers in content.goalkeepers_by_period.items():
        field = f"goalkeepersByPeriod['{period}']"
        yield field, HOME, goalkeepers.home_goalkeeper_lineup_id
        yield field, GUEST, goalkeepers.guest_goalkeeper_lineup_id
    yield "homeCaptainLineupId", HOME, content.home_captain_lineup_id
    yield "guestCaptainLineupId", GUEST, content.guest_captain_lineup_id
