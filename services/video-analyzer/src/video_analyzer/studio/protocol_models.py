"""Request, extraction, response and validation schemas of the paper protocol scanner."""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BeforeValidator, ConfigDict, Field, model_validator

from video_analyzer.schemas.draft import CamelCaseModel, GeminiStageUsageDiagnostics
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.context import ensure_system_snapshot
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.protocol_image import ProtocolImageMimeType, split_data_uri

CapColor = Literal["white", "blue"]
TeamSide = Literal["home", "guest"]
IssueSeverity = Literal["error", "warning"]
CapColorSource = Literal["hint", "team_name_match", "roster_name_match", "default_home_white"]
UnplacedFoulKind = Literal["exclusion", "penalty", "disqualification", "foul"]

WHITE: CapColor = "white"
BLUE: CapColor = "blue"
CAP_COLORS: tuple[CapColor, ...] = (WHITE, BLUE)
HOME: TeamSide = "home"
GUEST: TeamSide = "guest"
ERROR: IssueSeverity = "error"
WARNING: IssueSeverity = "warning"


def opposite_color(color: CapColor) -> CapColor:
    """Return the cap color worn by the other team."""
    return BLUE if color == WHITE else WHITE


class ProtocolActionCode(StrEnum):
    """Action codes (column ``Дія``) of the FWP Ukraine chronological protocol table."""

    GOAL = "Г"
    EXCLUSION = "В"
    EXCLUSION_WITH_SUBSTITUTION = "ВЗ"
    EXCLUSION_WITHOUT_SUBSTITUTION = "БЗ"
    RED_CARD = "ЧК"
    PENALTY = "П"
    UNREALIZED_PENALTY = "НР"
    TIMEOUT = "ТА"
    YELLOW_CARD = "ЖК"
    UNKNOWN = "UNKNOWN"


ACTION_EVENT_DEFINITION_IDS: Mapping[ProtocolActionCode, EventDefinitionId | None] = (
    MappingProxyType(
        {
            ProtocolActionCode.GOAL: wp.GOAL,
            ProtocolActionCode.EXCLUSION: wp.EXCLUSION,
            ProtocolActionCode.EXCLUSION_WITH_SUBSTITUTION: wp.RED_CARD,
            ProtocolActionCode.EXCLUSION_WITHOUT_SUBSTITUTION: wp.RED_CARD,
            ProtocolActionCode.RED_CARD: wp.RED_CARD,
            ProtocolActionCode.PENALTY: wp.PENALTY_COMMITTED,
            ProtocolActionCode.TIMEOUT: wp.TIMEOUT,
            ProtocolActionCode.UNREALIZED_PENALTY: wp.PENALTY_MISSED,
            # Kept on the protocol timeline for review and the later video alignment only.
            ProtocolActionCode.YELLOW_CARD: None,
            ProtocolActionCode.UNKNOWN: None,
        }
    )
)
"""System event definition recorded for each action code (``None``: no TTA event)."""

DISQUALIFICATION_CODES: frozenset[str] = frozenset(
    {
        ProtocolActionCode.EXCLUSION_WITH_SUBSTITUTION,
        ProtocolActionCode.EXCLUSION_WITHOUT_SUBSTITUTION,
        ProtocolActionCode.RED_CARD,
    }
)
TEAM_EVENT_CODES: frozenset[str] = frozenset({ProtocolActionCode.TIMEOUT})


class ProtocolFoulMark(StrEnum):
    """Personal foul marks of the roster column ``Фоли``."""

    EXCLUSION = "X"
    PENALTY = "П"
    CIRCLED_EXCLUSION = "CIRCLED_X"
    EXCLUSION_WITH_SUBSTITUTION = "ВЗ"
    EXCLUSION_WITHOUT_SUBSTITUTION = "БЗ"
    RED_CARD = "ЧК"
    UNKNOWN = "UNKNOWN"


class ProtocolChecksumName(StrEnum):
    """The four deterministic checksums of a protocol."""

    CLOCK_MONOTONIC = "clock_monotonic"
    RUNNING_SCORE_CONTINUITY = "running_score_continuity"
    PLAYER_GOAL_TALLIES = "player_goal_tallies"
    PLAYER_FOUL_COUNTS = "player_foul_counts"


class ProtocolIssueCode(StrEnum):
    """Machine-readable codes of protocol validation issues."""

    # clock_monotonic
    CLOCK_PARSE_ERROR = "CLOCK_PARSE_ERROR"
    CLOCK_OUT_OF_RANGE = "CLOCK_OUT_OF_RANGE"
    CLOCK_NON_MONOTONIC = "CLOCK_NON_MONOTONIC"
    PERIOD_SEQUENCE_INVALID = "PERIOD_SEQUENCE_INVALID"
    # running_score_continuity
    RUNNING_SCORE_MISMATCH = "RUNNING_SCORE_MISMATCH"
    MISSING_RUNNING_SCORE = "MISSING_RUNNING_SCORE"
    PERIOD_SCORE_MISMATCH = "PERIOD_SCORE_MISMATCH"
    FINAL_SCORE_MISMATCH = "FINAL_SCORE_MISMATCH"
    ROSTER_TOTAL_MISMATCH = "ROSTER_TOTAL_MISMATCH"
    SCORE_SUMMARY_INCOMPLETE = "SCORE_SUMMARY_INCOMPLETE"
    # player_goal_tallies
    PLAYER_GOAL_TALLY_MISMATCH = "PLAYER_GOAL_TALLY_MISMATCH"
    # player_foul_counts
    PLAYER_FOUL_COUNT_MISMATCH = "PLAYER_FOUL_COUNT_MISMATCH"
    PLAYER_FOUL_TYPE_MISMATCH = "PLAYER_FOUL_TYPE_MISMATCH"
    FOULS_EXCEED_MAX = "FOULS_EXCEED_MAX"
    ACTION_AFTER_DISQUALIFICATION = "ACTION_AFTER_DISQUALIFICATION"
    # Both roster checksums: player_goal_tallies and player_foul_counts
    DUPLICATE_ROSTER_CAP = "DUPLICATE_ROSTER_CAP"
    # Structural checks and team mapping
    NO_PROTOCOL_EVENTS = "NO_PROTOCOL_EVENTS"
    UNKNOWN_ACTION_CODE = "UNKNOWN_ACTION_CODE"
    CAP_COLOR_MISSING = "CAP_COLOR_MISSING"
    CAP_NUMBER_MISSING = "CAP_NUMBER_MISSING"
    CAP_NOT_IN_LINEUP = "CAP_NOT_IN_LINEUP"
    PENALTY_WITHOUT_OUTCOME = "PENALTY_WITHOUT_OUTCOME"
    ORPHAN_UNREALIZED_PENALTY = "ORPHAN_UNREALIZED_PENALTY"
    TIMEOUT_COUNT_MISMATCH = "TIMEOUT_COUNT_MISMATCH"
    CAP_COLOR_MAPPING_UNCERTAIN = "CAP_COLOR_MAPPING_UNCERTAIN"


# --------------------------------------------------------------------- lenient model output

# Vision models mix Latin look-alikes (and the digit 3) into Cyrillic codes.
_LATIN_TO_CYRILLIC = str.maketrans("ABEHKOPT3", "АВЕНКОРТЗ")
_COLOR_ALIASES: Mapping[str, CapColor] = MappingProxyType(
    # The last blue alias is the Latin letter that looks like the Cyrillic one before it.
    {"white": WHITE, "б": WHITE, "blue": BLUE, "с": BLUE, "c": BLUE}
)
_FOUL_MARK_ALIASES: Mapping[str, ProtocolFoulMark] = MappingProxyType(
    {
        "X": ProtocolFoulMark.EXCLUSION,
        "Х": ProtocolFoulMark.EXCLUSION,
        "В": ProtocolFoulMark.EXCLUSION,
        "CIRCLED_X": ProtocolFoulMark.CIRCLED_EXCLUSION,
        "Ⓧ": ProtocolFoulMark.CIRCLED_EXCLUSION,
        "⊗": ProtocolFoulMark.CIRCLED_EXCLUSION,
    }
)


def _none_to_empty(value: Any) -> Any:
    return [] if value is None else value


def _to_action_code(value: Any) -> ProtocolActionCode:
    letters = "".join(char for char in str(value or "").upper() if char.isalnum())
    try:
        return ProtocolActionCode(letters.translate(_LATIN_TO_CYRILLIC))
    except ValueError:
        return ProtocolActionCode.UNKNOWN


def _to_foul_mark(value: Any) -> ProtocolFoulMark:
    text = str(value or "").strip().upper()
    if text in _FOUL_MARK_ALIASES:
        return _FOUL_MARK_ALIASES[text]
    cyrillic = text.translate(_LATIN_TO_CYRILLIC)
    if cyrillic in _FOUL_MARK_ALIASES:
        return _FOUL_MARK_ALIASES[cyrillic]
    try:
        return ProtocolFoulMark(cyrillic)
    except ValueError:
        return ProtocolFoulMark.UNKNOWN


def _to_cap_color(value: Any) -> CapColor | None:
    return _COLOR_ALIASES.get(str(value or "").strip().casefold())


def _to_cap_number(value: Any) -> int | None:
    """Accept ``7``, ``"07"``; a dot, a blank cell or any other text means "no cap number"."""
    text = str(value).strip()
    if not (text.isascii() and text.isdigit()):
        return None
    return int(text) or None


_ActionCodeField = Annotated[ProtocolActionCode, BeforeValidator(_to_action_code)]
_FoulMarkField = Annotated[ProtocolFoulMark, BeforeValidator(_to_foul_mark)]
_CapColorField = Annotated[CapColor | None, BeforeValidator(_to_cap_color)]
_CapNumberField = Annotated[int | None, BeforeValidator(_to_cap_number)]
_CountList = Annotated[list[int | None], BeforeValidator(_none_to_empty)]
_PeriodList = Annotated[list[int], BeforeValidator(_none_to_empty)]


# --------------------------------------------------------------------- request


class ProtocolParseRequest(CamelCaseModel):
    """Payload accepted by ``POST /v1/studio/protocol/parse``."""

    model_config = ConfigDict(extra="forbid")

    studio_snapshot: MatchStudioSnapshot
    # Raw base64 or a ``data:image/...;base64,`` URI; decoded and verified by the parser.
    image_base64: str = Field(min_length=1, repr=False)
    image_mime_type: ProtocolImageMimeType = "image/jpeg"
    home_cap_color_hint: CapColor | None = None

    @model_validator(mode="after")
    def _validate_system_catalog(self) -> ProtocolParseRequest:
        """Reject unknown sports and custom (non-system) event definitions with a 422."""
        ensure_system_snapshot(self.studio_snapshot)
        return self

    @model_validator(mode="after")
    def _reconcile_data_uri_mime_type(self) -> ProtocolParseRequest:
        """Use the MIME type of a data URI unless ``imageMimeType`` explicitly contradicts it."""
        declared, _ = split_data_uri(self.image_base64)
        if declared is None or declared == self.image_mime_type:
            return self
        if "image_mime_type" in self.model_fields_set:
            raise ValueError(
                f"imageMimeType {self.image_mime_type} contradicts the {declared} data URI."
            )
        self.image_mime_type = declared
        return self


# --------------------------------------------------------------------- extracted sections


class ProtocolHeader(CamelCaseModel):
    """Header (``ДЕТАЛІ ГРИ``) of the protocol, exactly as written."""

    game_number: str | None = None
    white_team_name: str | None = None
    blue_team_name: str | None = None
    venue: str | None = None
    date: str | None = None
    time: str | None = None


class ProtocolTeamScoreSummary(CamelCaseModel):
    """One team's row of the ``РЕЗУЛЬТАТ`` table; unreadable or blank cells are ``None``."""

    goals_by_period: _CountList = Field(default_factory=list)
    shootout_goals: int | None = None
    total_goals: int | None = None
    timeout_periods: _PeriodList = Field(default_factory=list)


class ProtocolScoreSummary(CamelCaseModel):
    """The ``РЕЗУЛЬТАТ`` table, including the ``ТАЙМ-АУТ`` check marks."""

    white: ProtocolTeamScoreSummary = Field(default_factory=ProtocolTeamScoreSummary)
    blue: ProtocolTeamScoreSummary = Field(default_factory=ProtocolTeamScoreSummary)

    def for_color(self, color: CapColor) -> ProtocolTeamScoreSummary:
        """Return the row of the team wearing ``color`` caps."""
        return self.white if color == WHITE else self.blue


class ProtocolRosterEntry(CamelCaseModel):
    """One player row of a roster table."""

    cap_number: int
    player_name: str | None = None
    participated: bool | None = None
    foul_marks: Annotated[list[_FoulMarkField], BeforeValidator(_none_to_empty)] = Field(
        default_factory=list
    )
    # Tally marks per period in period order; ``None`` marks an unreadable cell.
    goals_by_period: _CountList = Field(default_factory=list)


class ProtocolTeamRosterSummary(CamelCaseModel):
    """One team's roster table with its ``ВСЬОГО`` (goal totals per period) cells."""

    players: Annotated[list[ProtocolRosterEntry], BeforeValidator(_none_to_empty)] = Field(
        default_factory=list
    )
    total_goals_by_period: _CountList = Field(default_factory=list)


class ProtocolRosterSummaries(CamelCaseModel):
    """Both roster tables: white caps on the left, blue caps on the right."""

    white: ProtocolTeamRosterSummary = Field(default_factory=ProtocolTeamRosterSummary)
    blue: ProtocolTeamRosterSummary = Field(default_factory=ProtocolTeamRosterSummary)

    def for_color(self, color: CapColor) -> ProtocolTeamRosterSummary:
        """Return the roster of the team wearing ``color`` caps."""
        return self.white if color == WHITE else self.blue


class RawProtocolEvent(CamelCaseModel):
    """One chronological row as read by the vision model, before any validation."""

    period_number: int
    clock: str | None = None
    cap_number: _CapNumberField = None
    cap_color: _CapColorField = None
    action_code: _ActionCodeField = ProtocolActionCode.UNKNOWN
    running_score: str | None = None


class RawProtocolExtraction(CamelCaseModel):
    """Complete structured reading of one protocol image."""

    header: ProtocolHeader
    rosters: ProtocolRosterSummaries
    events: list[RawProtocolEvent]
    score_summary: ProtocolScoreSummary


# --------------------------------------------------------------------- response


class ProtocolCapColorMapping(CamelCaseModel):
    """Which team wore which cap color, and how that was established."""

    home_cap_color: CapColor
    guest_cap_color: CapColor
    source: CapColorSource
    confidence: float = Field(ge=0.0, le=1.0)

    def side_of(self, color: CapColor | None) -> TeamSide | None:
        """Return the side wearing ``color`` caps (``None`` for an unknown color)."""
        if color is None:
            return None
        return HOME if color == self.home_cap_color else GUEST


class ParsedProtocolEvent(CamelCaseModel):
    """One validated row of the chronological protocol table.

    ``normalized_match_time_sec`` is the period-scoped elapsed clean time
    (``periodDurationMinutes * 60 - clockSeconds``), the value .NET stores as a locked
    ``NormalizedMatchTime``. It is ``None`` when the clock is unreadable or out of range.
    """

    row_index: int = Field(ge=0)
    period_number: int
    clock: str | None = None
    clock_seconds: int | None = None
    normalized_match_time_sec: int | None = None
    action_code: ProtocolActionCode
    # Likely code of an ``UNKNOWN`` row for the reviewer; it never replaces ``action_code``.
    suggested_action_code: ProtocolActionCode | None = None
    mapped_event_definition_id: UUID | None = None
    is_team_event: bool = False
    is_disqualification: bool = False
    cap_number: int | None = None
    cap_color: CapColor | None = None
    team_side: TeamSide | None = None
    match_lineup_id: UUID | None = None
    # ``White-Blue`` running score as written, plus its parsed parts.
    running_score: str | None = None
    white_score: int | None = None
    blue_score: int | None = None
    issue_codes: list[ProtocolIssueCode] = Field(default_factory=list)
    needs_review: bool = False


class ProtocolValidationIssue(CamelCaseModel):
    """One problem found by a checksum or a structural check."""

    code: ProtocolIssueCode
    severity: IssueSeverity = ERROR
    message: str
    # ``None`` for structural checks and the team mapping.
    checksum: ProtocolChecksumName | None = None
    row_indexes: list[int] = Field(default_factory=list)
    period_number: int | None = None
    cap_color: CapColor | None = None
    cap_number: int | None = None


class ProtocolChecksumResult(CamelCaseModel):
    """Outcome of one checksum; it passes when it raised no error-severity issue."""

    name: ProtocolChecksumName
    passed: bool
    error_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)


class ProtocolValidationReport(CamelCaseModel):
    """All checksum results and issues; valid when there is no error-severity issue."""

    is_valid: bool
    error_count: int = Field(ge=0)
    warning_count: int = Field(ge=0)
    checksums: list[ProtocolChecksumResult]
    issues: list[ProtocolValidationIssue] = Field(default_factory=list)


class ProtocolUnplacedRosterHint(CamelCaseModel):
    """Roster foul marks of one player without a row on the timeline.

    Such a foul has no period and no clock, so it cannot become a timeline event. The hint tells
    the video analysis and the reviewer what to look for.
    """

    team_side: TeamSide
    cap_color: CapColor
    cap_number: int = Field(ge=1)
    match_lineup_id: UUID | None = None
    # ``foul`` when the surplus marks are of several types or illegible.
    kind: UnplacedFoulKind
    count: int = Field(ge=1)
    reason: str


class ProtocolParseResponse(CamelCaseModel):
    """Validated protocol returned by ``POST /v1/studio/protocol/parse``."""

    match_id: UUID
    header: ProtocolHeader
    cap_color_mapping: ProtocolCapColorMapping
    score_summary: ProtocolScoreSummary
    rosters: ProtocolRosterSummaries
    events: list[ParsedProtocolEvent]
    validation: ProtocolValidationReport
    unplaced_roster_hints: list[ProtocolUnplacedRosterHint] = Field(default_factory=list)
    gemini_usage: GeminiStageUsageDiagnostics
