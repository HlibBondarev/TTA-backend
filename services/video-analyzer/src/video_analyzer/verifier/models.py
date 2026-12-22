"""Verdict models and result containers for the clip-based Pass 1 verifier."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

# UNVERIFIED_REASON is re-exported: it lives with the candidate models so Pass 1 stages can use
# it without importing the verifier package.
from video_analyzer.pass1.bbox import BBOX_VALUES
from video_analyzer.pass1.models import (
    ACTING_TEAM_UNKNOWN,
    ActingTeam,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.models import UNVERIFIED_REASON as UNVERIFIED_REASON
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.sport.profile import GoalCue, StoppageReason

RELABEL_REJECTED_REASON: str = "VERIFIER_RELABEL_REJECTED"
LOW_VERIFIER_CONFIDENCE_REASON: str = "LOW_VERIFIER_CONFIDENCE"
LOW_VERIFIER_CONFIDENCE_THRESHOLD: float = 0.6
RETIME_REJECTED_REASON: str = "VERIFIER_RETIME_REJECTED"
GOAL_WITHOUT_STOPPAGE_REASON: str = "GOAL_WITHOUT_STOPPAGE"
# A tracked-team action created from a goal back-tracking clip (#182).
GOAL_CAUSE_BACKTRACKED_REASON: str = "GOAL_CAUSE_BACKTRACKED"
# A goal whose post-goal cues did not confirm it and that had no valid non-goal relabel (#212).
GOAL_CONFIRMATION_CUES_MISSING: str = "GOAL_CONFIRMATION_CUES_MISSING"
# The goal-reason stoppage pair of a rejected or relabeled-away goal was removed (#212).
REJECTED_GOAL_STOPPAGE_DROPPED: str = "REJECTED_GOAL_STOPPAGE_DROPPED"
# A goal whose stoppage is too short to be trusted: kept for review, or dropped below the
# profile's minimum goal stoppage (#236).
SHORT_GOAL_STOPPAGE_REASON: str = "SHORT_GOAL_STOPPAGE"
# More goals of one team were detected than the final score given as a runtime hint (#236).
FINAL_SCORE_MISMATCH_REASON: str = "FINAL_SCORE_MISMATCH"


ACTOR_BBOX_DESCRIPTION: str = (
    "Normalized [x1, y1, x2, y2] box (fractions in [0, 1], x1 < x2, y1 < y2) around the acting "
    "player of the final label; null when not provided or the actor is not visible."
)
ACTOR_TIME_DESCRIPTION: str = (
    "Seconds from the start of the clip at which the acting player is inside "
    "actor_bbox_normalized; null when no box is given."
)


def discard_invalid_clip_time(value: Any) -> Any:
    """Read a negative or non-finite optional clip time as missing (``None``).

    The time only locates the optional actor box (#213): an unusable value is discarded so it
    can never invalidate the rest of the answer.
    """
    is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
    if is_number and (not math.isfinite(value) or value < 0.0):
        return None
    return value


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def discard_malformed_bbox(value: Any) -> Any:
    """Read an optional actor box that is not 4 finite numbers as missing (``None``).

    The box is only a Pass 2 hint (#213): a malformed one is discarded so it can never
    invalidate the rest of the answer or its batch. Coordinate order and range are checked
    later by :func:`video_analyzer.pass1.bbox.normalize_bbox`.
    """
    if value is None:
        return None
    is_box = isinstance(value, (list, tuple)) and len(value) == BBOX_VALUES
    if not is_box or not all(_is_finite_number(item) for item in value):
        return None
    return value


class VerdictKind(StrEnum):
    """Decision the verifier returns for one candidate clip."""

    KEEP = "keep"
    DROP = "drop"
    RELABEL = "relabel"
    RETIME = "retime"


class VerifierVerdict(BaseModel):
    """Structured verdict for one candidate of a verification batch."""

    item_id: int = Field(description="Identifier of the clip this verdict refers to.")
    verdict: VerdictKind
    relabel_prompt_code: str | None = Field(
        default=None,
        description="Allowed alternative promptCode; only meaningful when verdict is relabel.",
    )
    retime_offset_sec: float | None = Field(
        default=None,
        description="Seconds the anchor really happens after its claimed moment; only "
        "meaningful when verdict is retime.",
    )
    acting_team: ActingTeam = Field(default=ACTING_TEAM_UNKNOWN)
    is_live_play: bool = Field(default=True)
    actor_cap_color: str | None = Field(default=None)
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str | None = Field(default=None)
    stoppage_reason: StoppageReason | None = Field(
        default=None,
        description="What the whistle of a StoppageStart clip really was; null for event clips "
        "and other anchor types. Any value outside the enum is rejected.",
    )
    goal_cues: list[GoalCue] | None = Field(
        default=None,
        description="Post-goal cues observed in a goal clip (#212); null for every other event "
        "clip and for anchor clips. Any value outside the enum is rejected.",
    )
    actor_bbox_normalized: list[float] | None = Field(
        default=None, description=ACTOR_BBOX_DESCRIPTION
    )
    actor_time_sec: float | None = Field(default=None, ge=0.0, description=ACTOR_TIME_DESCRIPTION)

    _discard_invalid_actor_time = field_validator("actor_time_sec", mode="before")(
        discard_invalid_clip_time
    )
    _discard_malformed_actor_bbox = field_validator("actor_bbox_normalized", mode="before")(
        discard_malformed_bbox
    )


class VerifierBatchResponse(BaseModel):
    """Structured JSON response expected from Gemini for one verification batch."""

    verdicts: list[VerifierVerdict] = Field(default_factory=list)


class VerdictStatus(StrEnum):
    """Whether a verification item received a verdict."""

    VERDICT = "verdict"
    MISSING = "missing"
    SKIPPED = "skipped"


@dataclass(slots=True)
class VerdictRecord:
    """Machine-readable account of one verified item, kept for replayable debug artifacts.

    ``label`` and ``event_definition_id`` describe the candidate as submitted; the ``final_*``
    fields describe it after the verdict was applied. ``survived`` is False when the verdict or
    the post-verification pruning removed the item.
    """

    item_id: int
    is_anchor: bool
    video_time_sec: float
    period_number: int
    label: str
    clip_start_sec: float
    clip_end_sec: float
    fps: int
    status: VerdictStatus
    event_definition_id: UUID | None = None
    verdict: VerdictKind | None = None
    relabel_prompt_code: str | None = None
    relabel_event_definition_id: UUID | None = None
    retime_offset_sec: float | None = None
    acting_team: ActingTeam | None = None
    is_live_play: bool | None = None
    actor_cap_color: str | None = None
    confidence: float | None = None
    rationale: str | None = None
    # Stoppage reason the verifier reported for a StoppageStart clip (#211).
    stoppage_reason: StoppageReason | None = None
    # Post-goal cues the verifier reported for a goal clip (#212).
    goal_cues: list[GoalCue] | None = None
    # Actor box and clip-relative time the verifier reported (#213), as answered.
    actor_bbox_normalized: list[float] | None = None
    actor_time_sec: float | None = None
    final_label: str | None = None
    final_event_definition_id: UUID | None = None
    # Time of the candidate after the verdict (differs from ``video_time_sec`` after a retime).
    final_video_time_sec: float | None = None
    survived: bool = True
    # Verifier model the item was routed to; ``None`` for a skipped item.
    model_name: str | None = None
    # ``id()`` of the verified candidate object: links the record to upstream debug ids within
    # the running process only and is never persisted.
    subject_object_id: int = 0


class GoalCauseVerdict(BaseModel):
    """Answer for one goal back-tracking clip: the tracked-team action that caused the goal."""

    item_id: int = Field(description="Identifier of the clip this answer refers to.")
    cause_prompt_code: str | None = Field(
        default=None,
        description="promptCode of the causing action from the clip's eligible list; null when "
        "no eligible tracked-team action caused the goal.",
    )
    cause_offset_sec: float | None = Field(
        default=None,
        ge=0.0,
        description="Seconds from the clip start to the causing action (before the goal).",
    )
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str | None = Field(default=None)
    actor_bbox_normalized: list[float] | None = Field(
        default=None, description=ACTOR_BBOX_DESCRIPTION
    )
    actor_time_sec: float | None = Field(default=None, ge=0.0, description=ACTOR_TIME_DESCRIPTION)

    _discard_invalid_actor_time = field_validator("actor_time_sec", mode="before")(
        discard_invalid_clip_time
    )
    _discard_malformed_actor_bbox = field_validator("actor_bbox_normalized", mode="before")(
        discard_malformed_bbox
    )


class GoalCauseBatchResponse(BaseModel):
    """Structured JSON response expected from Gemini for one back-tracking batch."""

    verdicts: list[GoalCauseVerdict] = Field(default_factory=list)


class GoalCauseStatus(StrEnum):
    """What a goal back-tracking clip changed."""

    CREATED = "created"
    CONFIRMED = "confirmed"
    NO_CAUSE = "no_cause"
    REJECTED = "rejected"
    LOW_CONFIDENCE = "low_confidence"
    MISSING = "missing"


@dataclass(slots=True)
class GoalCauseOutcome:
    """Machine-readable account of one goal back-tracking clip.

    ``goal_object_id`` and ``cause_object_id`` are the ``id()`` of the goal and of the created or
    confirmed candidate within the running process (0 when none); they are never persisted.
    """

    item_id: int
    goal_video_time_sec: float
    goal_event_definition_id: UUID
    clip_start_sec: float
    clip_end_sec: float
    status: GoalCauseStatus
    cause_prompt_code: str | None = None
    cause_event_definition_id: UUID | None = None
    cause_video_time_sec: float | None = None
    confidence: float | None = None
    detail: str | None = None
    # Sanitized actor box of the cause and the absolute video time it was localized at (#213).
    actor_bbox_normalized: list[float] | None = None
    actor_time_sec: float | None = None
    goal_object_id: int = 0
    cause_object_id: int = 0


@dataclass(slots=True)
class VerificationResult:
    """Verified events and anchors plus the accounting data of the verification stage."""

    events: list[Pass1EventCandidate]
    anchors: list[Pass1AnchorCandidate]
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # One record per verification item; empty when the stage did not run or failed open.
    verdicts: list[VerdictRecord] = field(default_factory=list)
    # One outcome per goal back-tracking clip (#182) and the candidates it created.
    goal_causes: list[GoalCauseOutcome] = field(default_factory=list)
    goal_cause_candidates: list[Pass1EventCandidate] = field(default_factory=list)
