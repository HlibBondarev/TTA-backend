"""Internal Pass 1 VLM structured output and deduplicated candidate models."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, Field
from pydantic.json_schema import SkipJsonSchema

from video_analyzer.schemas.draft import GeminiTokenUsage, TimeAnchorType
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import StoppageReason, zone_side

ActingTeam = Literal["tracked", "opponent", "unknown"]
AttackDirection = Literal["left", "right", "unknown"]
ACTING_TEAM_TRACKED: ActingTeam = "tracked"
ACTING_TEAM_OPPONENT: ActingTeam = "opponent"
ACTING_TEAM_UNKNOWN: ActingTeam = "unknown"
ATTACK_DIRECTION_UNKNOWN: AttackDirection = "unknown"
# Review reason of a candidate kept although the verifier never confirmed it (fail open).
UNVERIFIED_REASON: str = "UNVERIFIED"
GoalSide = Literal["left", "right"]


def new_event_id() -> UUID:
    """A fresh id for a candidate's future draft event (looked up at call time)."""
    return uuid4()


class Pass1RawEvent(BaseModel):
    """Raw candidate event emitted by Gemini relative to a single video chunk."""

    time_sec: float = Field(
        ge=0.0,
        description="Offset in seconds from the start of this video chunk when the action occurs.",
    )
    prompt_code: str = Field(
        description=(
            "Exact promptCode from the provided eventDefinitions catalog (never invent names)."
        ),
    )
    period_number: int = Field(
        ge=1,
        description="Match period number (1-indexed, e.g., 1..4 for quarters).",
    )
    actor_bbox_normalized: list[float] | None = Field(
        default=None,
        description="Approximate normalized [x1, y1, x2, y2] in [0, 1] for the acting player.",
    )
    pool_zone_hint: str | None = Field(
        default=None,
        description="Brief pool area label such as center_forward, right_wing_5m, or home_goal.",
    )
    goal_side: GoalSide | None = Field(
        default=None,
        description=(
            "Absolute goal nearest the action as seen in the frame (left or right); null when "
            "the action is not near either goal. Any other value is rejected."
        ),
    )
    cap_color_hint: str | None = Field(
        default=None,
        description="Observed cap color of the acting player (e.g., white, blue, red).",
    )
    acting_team: ActingTeam = Field(
        default=ACTING_TEAM_UNKNOWN,
        description="Team of the acting player: tracked, opponent or unknown (internal field).",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str | None = Field(
        default=None,
        description="Brief visual/audio justification for why this action was detected.",
    )


class Pass1RawAnchor(BaseModel):
    """Raw time anchor candidate emitted by Gemini relative to a single video chunk."""

    time_sec: float = Field(
        ge=0.0,
        description="Offset in seconds from the start of this chunk.",
    )
    period_number: int = Field(ge=1)
    type: TimeAnchorType
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: str | None = Field(
        default=None,
        description=(
            "Audio/visual evidence such as referee sprint whistle, period horn, or timeout signal."
        ),
    )
    stoppage_reason: StoppageReason | None = Field(
        default=None,
        description=(
            "Why the whistle of a StoppageStart sounded; null for every other anchor type. Any "
            "value outside the enum is rejected."
        ),
    )


class Pass1ChunkResult(BaseModel):
    """Structured JSON response expected from Gemini for each chunk."""

    tracked_attack_direction: AttackDirection = Field(
        default=ATTACK_DIRECTION_UNKNOWN,
        description="Goal side (left/right) the tracked team attacks at chunk start (internal).",
    )
    period_events: list[Pass1RawEvent] = Field(default_factory=list)
    time_anchors: list[Pass1RawAnchor] = Field(default_factory=list)
    token_usage: Annotated[GeminiTokenUsage | None, SkipJsonSchema()] = Field(
        default=None,
        exclude=True,
    )


@dataclass(slots=True)
class Pass1EventCandidate:
    """Absolute-time deduplicated Pass 1 candidate mapped to an authoritative EventDefinition."""

    video_time_sec: float
    definition: EventDefinition
    period_number: int
    actor_bbox_normalized: list[float] | None
    pool_zone_hint: str | None
    cap_color_hint: str | None
    confidence: float
    evidence: str | None = None
    needs_review: bool = False
    review_reasons: list[str] = field(default_factory=list)
    acting_team: ActingTeam = ACTING_TEAM_UNKNOWN
    # Goal side the tracked team attacks, as reported for the chunk the event came from.
    tracked_attack_direction: AttackDirection = ATTACK_DIRECTION_UNKNOWN
    # Goal the tracked team defends at this event according to the resolved match orientation,
    # and the period it was resolved for; ``None`` while the orientation is unresolved.
    orientation_defended_side: GoalSide | None = None
    orientation_period_number: int | None = None
    # Absolute goal nearest the action as reported by Pass 1 (#182); ``None`` when not reported.
    goal_side: GoalSide | None = None
    # Absolute video time at which ``actor_bbox_normalized`` was localized (#213), e.g. by a
    # verifier relabel or goal back-tracking; ``None``: the box applies to ``video_time_sec``.
    actor_time_sec: float | None = None
    # Id of the draft event built from this candidate, known before the draft so diagnostics
    # (e.g. ``DUPLICATE_SUPPRESSED``, #203) can name the event that was kept.
    event_id: UUID = field(default_factory=lambda: new_event_id())

    def effective_attack_direction(self) -> AttackDirection:
        """Goal the tracked team attacks: the resolved orientation first, else Pass 1's report."""
        if self.orientation_defended_side is None:
            return self.tracked_attack_direction
        return "right" if self.orientation_defended_side == "left" else "left"

    def observed_goal_side(self) -> GoalSide | None:
        """Goal the action happened at: the reported ``goal_side`` first, else an absolute zone.

        Relative zone hints (``tracked_goal_area``) never name a side, so they return ``None``.
        """
        return self.goal_side or zone_side(self.pool_zone_hint)


@dataclass(slots=True)
class Pass1AnchorCandidate:
    """Absolute-time reconciled time anchor candidate."""

    video_time_sec: float
    period_number: int
    type: TimeAnchorType
    confidence: float
    needs_review: bool = False
    evidence: str | None = None
    # True only after the clip verifier explicitly confirmed this anchor (keep verdict).
    verified: bool = False
    # Why a StoppageStart's whistle sounded (#211): from Pass 1, then the verifier's verified
    # reason; ``None`` for other anchor types and for pre-#211 results.
    stoppage_reason: StoppageReason | None = None

    def add_evidence_note(self, note: str) -> None:
        """Append a diagnostic ``note`` to ``evidence`` (once), keeping the original text first."""
        current = self.evidence or ""
        if note in current:
            return
        self.evidence = f"{current} | {note}" if current else note


@dataclass(slots=True)
class LabelConflictGroup:
    """Candidates from different chunks that overlap in time but carry different labels.

    The deduplicator never merges such candidates (they have different event definitions), so
    the verifier receives the group to settle which label is correct.
    """

    candidates: list[Pass1EventCandidate]
