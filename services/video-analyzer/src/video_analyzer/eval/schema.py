"""Ground-truth label schemas and a lenient view of a generated draft for offline scoring.

Two label formats are supported and dispatched on ``schemaVersion`` by :func:`parse_labels`:

* ``1.0`` (default): the clip format (``clipId``, ``events[].timeSec``, ``anchors``).
* ``1.0-ground-truth``: the coach-verified full-match format (``periods``,
  ``groundTruthEvents``, ``groundTruthTimeAnchors``, ``v3ModelComparisons``).

Label models reject unknown keys (``extra="forbid"``) so a renamed key fails loudly instead of
silently parsing zero labels. Free-text fields copied from model output or written by the coach
(anchor ``evidence``, ``coachNote``, ``reason``, ``rawCoachEntry``) are accepted as-is and are
never validated or scored.
"""

from __future__ import annotations

import json
from typing import Any, Literal
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

from video_analyzer.schemas.draft import CamelCaseModel, TimeAnchorType

FULL_MATCH_SCHEMA_VERSION = "1.0-ground-truth"
CLIP_SCHEMA_VERSION = "1.0"


class StrictCamelCaseModel(CamelCaseModel):
    """camelCase model that rejects unknown keys."""

    model_config = ConfigDict(**CamelCaseModel.model_config, extra="forbid")


# --------------------------------------------------------------------------------------------
# Clip label format (schemaVersion "1.0")
# --------------------------------------------------------------------------------------------


class LabeledEvent(StrictCamelCaseModel):
    """One ground-truth game event marked by a coach."""

    time_sec: float = Field(ge=0.0, description="Event time in video seconds.")
    event_definition_id: UUID = Field(
        description="Canonical TTA event definition id (eventDefinitions[].id in the snapshot)."
    )
    period_number: int | None = Field(default=None, ge=1)
    cap_number: int | None = Field(
        default=None,
        ge=0,
        description="Cap number of the acting tracked-team player; null when not applicable.",
    )
    notes: str | None = None


class LabeledAnchor(StrictCamelCaseModel):
    """One ground-truth timeline anchor (period boundary or stoppage)."""

    time_sec: float = Field(ge=0.0)
    type: TimeAnchorType
    period_number: int | None = Field(default=None, ge=1)


class GroundTruthLabels(StrictCamelCaseModel):
    """Coach-provided labels for one clip. Real clip labels are kept out of the repository."""

    schema_version: str = CLIP_SCHEMA_VERSION
    clip_id: str = Field(min_length=1, description="Free-form clip identifier, e.g. clip1-dev.")
    description: str | None = None
    events: list[LabeledEvent] = Field(default_factory=list)
    anchors: list[LabeledAnchor] = Field(default_factory=list)


# --------------------------------------------------------------------------------------------
# Full-match ground-truth format (schemaVersion "1.0-ground-truth")
# --------------------------------------------------------------------------------------------


class GroundTruthPeriod(StrictCamelCaseModel):
    """Timing of one match period in video seconds."""

    period_number: int = Field(ge=1)
    whistle_start_sec: float = Field(ge=0.0, allow_inf_nan=False)
    clock_start_first_touch_sec: float = Field(ge=0.0, allow_inf_nan=False)
    period_end_sec: float = Field(ge=0.0, allow_inf_nan=False)
    tracked_defended_goal_side: str | None = None
    tracked_attacked_goal_side: str | None = None


class GroundTruthEvent(StrictCamelCaseModel):
    """One coach-verified game event of the full match."""

    source: str = Field(min_length=1, description="Origin key, e.g. v3_row_01_e01 or missed_fn_01.")
    video_time_sec: float = Field(ge=0.0, allow_inf_nan=False)
    period_number: int | None = Field(default=None, ge=1)
    event_definition_id: UUID
    short_name: str | None = None
    is_positive: bool | None = None
    cap_color: str | None = None
    cap_number: int | None = Field(default=None, ge=0)
    cap_number_candidates: list[int] | None = None
    is_lead_to_goal: bool = False
    note: Any = None

    @property
    def accepted_cap_numbers(self) -> frozenset[int]:
        """Every cap number accepted as correct (the exact cap plus any listed candidate)."""
        return _accepted_caps(self.cap_number, self.cap_number_candidates)


class GroundTruthAnchor(StrictCamelCaseModel):
    """One coach-verified timeline anchor. ``evidence`` is unverified model text, never scored."""

    period_number: int | None = Field(default=None, ge=1)
    type: TimeAnchorType
    video_time_sec: float = Field(ge=0.0, allow_inf_nan=False)
    model_video_time_sec: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Time of the draft anchor the coach mapped to this anchor.",
    )
    was_missed_by_v3: bool | None = None
    evidence: Any = None
    coach_note: Any = None
    whistle_video_time_sec: float | None = Field(default=None, allow_inf_nan=False)
    first_ball_touch_video_time_sec: float | None = Field(default=None, allow_inf_nan=False)

    @property
    def scored_time_sec(self) -> float:
        """Reference time: ``PeriodStart`` is scored against the first ball touch when known."""
        if (
            self.type == TimeAnchorType.PERIOD_START
            and self.first_ball_touch_video_time_sec is not None
        ):
            return self.first_ball_touch_video_time_sec
        return self.video_time_sec


class FalsePositiveAnchor(StrictCamelCaseModel):
    """A draft anchor the coach marked as spurious (informational, not used for matching)."""

    model_anchor_index: int | None = None
    model_video_time_sec: float
    type: TimeAnchorType
    real_period_number: int | None = Field(default=None, ge=1)
    reason: Any = None


class ComparisonGroundTruth(StrictCamelCaseModel):
    """The coach's verdict for one draft event row of a model comparison."""

    is_false_positive: bool
    video_time_sec: float | None = None
    period_number: int | None = Field(default=None, ge=1)
    event_definition_id: UUID | None = None
    short_name: str | None = None
    is_positive: bool | None = None
    cap_color: str | None = None
    cap_number: int | None = Field(default=None, ge=0)
    cap_number_candidates: list[int] | None = None
    is_lead_to_goal: bool = False
    raw_coach_entry: Any = None
    coach_note: Any = None


class ModelComparison(StrictCamelCaseModel):
    """One draft event row mapped by the coach to a ground-truth event (or marked spurious).

    ``model`` is a copy of the draft output kept for readability; the scorer reads the draft
    itself, so the copy is accepted without validation.
    """

    row: int = Field(ge=1)
    debug_id: str | None = None
    draft_event_id: UUID
    model: dict[str, Any] | None = None
    ground_truth: ComparisonGroundTruth

    @property
    def source_key(self) -> str:
        """The ``groundTruthEvents[].source`` key this row is expected to link to."""
        return f"v3_row_{self.row:02d}_{self.debug_id}"


class FullMatchGroundTruth(StrictCamelCaseModel):
    """Coach-verified ground truth for a full match. Real files are kept out of the repository."""

    schema_version: Literal["1.0-ground-truth"]
    video_file: str | None = None
    match_id: UUID | None = None
    tracked_team_id: UUID | None = None
    sport_id: UUID | None = None
    tracked_cap_color: str | None = None
    opponent_cap_color: str | None = None
    video_duration_sec: float | None = Field(default=None, ge=0.0)
    domain_rules: dict[str, Any] = Field(default_factory=dict)
    periods: list[GroundTruthPeriod] = Field(default_factory=list)
    ground_truth_events: list[GroundTruthEvent] = Field(default_factory=list)
    ground_truth_time_anchors: list[GroundTruthAnchor] = Field(default_factory=list)
    v3_false_positive_time_anchors: list[FalsePositiveAnchor] = Field(default_factory=list)
    v3_model_comparisons: list[ModelComparison] = Field(default_factory=list)

    @model_validator(mode="after")
    def _comparisons_link_to_events(self) -> FullMatchGroundTruth:
        verdicts: dict[UUID, set[bool]] = {}
        for comparison in self.v3_model_comparisons:
            verdicts.setdefault(comparison.draft_event_id, set()).add(
                comparison.ground_truth.is_false_positive
            )
            if not comparison.ground_truth.is_false_positive:
                self.linked_event_index(comparison)
        conflicting = sorted(str(key) for key, seen in verdicts.items() if len(seen) > 1)
        if conflicting:
            raise ValueError(
                "v3ModelComparisons mixes false-positive and real-event verdicts for draftEventId "
                + ", ".join(conflicting)
                + "."
            )
        return self

    @property
    def label_id(self) -> str:
        """Human-readable identifier for report headers."""
        return self.video_file or str(self.match_id or "full-match")

    def linked_event_index(self, comparison: ModelComparison) -> int | None:
        """Return the ``groundTruthEvents`` index a comparison row maps to.

        The row links by ``source`` key (``v3_row_<row>_<debugId>``); when no source matches,
        it falls back to the single event with the same time and event definition.

        Raises:
            ValueError: If a real-event row resolves to no event or to more than one event.
        """
        if comparison.ground_truth.is_false_positive:
            return None
        by_source = [
            idx
            for idx, event in enumerate(self.ground_truth_events)
            if event.source == comparison.source_key
        ]
        candidates = by_source or self._events_equal_to(comparison.ground_truth)
        if len(candidates) != 1:
            raise ValueError(
                f"v3ModelComparisons row {comparison.row} must link to exactly one "
                f"groundTruthEvents entry (found {len(candidates)})."
            )
        return candidates[0]

    def _events_equal_to(self, truth: ComparisonGroundTruth) -> list[int]:
        return [
            idx
            for idx, event in enumerate(self.ground_truth_events)
            if event.video_time_sec == truth.video_time_sec
            and event.event_definition_id == truth.event_definition_id
        ]


def _accepted_caps(cap_number: int | None, candidates: list[int] | None) -> frozenset[int]:
    accepted = set(candidates or [])
    if cap_number is not None:
        accepted.add(cap_number)
    return frozenset(accepted)


def parse_labels(text: str) -> GroundTruthLabels | FullMatchGroundTruth:
    """Parse a labels JSON document, dispatching on its ``schemaVersion``.

    Raises:
        pydantic.ValidationError: If the document does not match the selected schema.
        ValueError: If the text is not a JSON object.
    """
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise ValueError("labels file must contain a JSON object.")
    if payload.get("schemaVersion") == FULL_MATCH_SCHEMA_VERSION:
        return FullMatchGroundTruth.model_validate(payload)
    return GroundTruthLabels.model_validate(payload)


# --------------------------------------------------------------------------------------------
# Lenient draft view
# --------------------------------------------------------------------------------------------


class EvalDraftCandidate(CamelCaseModel):
    """One ranked lineup candidate of a draft event (only the fields the scorer needs)."""

    cap_number: int | None = None
    score: float | None = None


class EvalDraftEvent(CamelCaseModel):
    """Only the draft event fields the scorer needs (unknown fields are ignored)."""

    id: UUID | None = None
    video_time_sec: float
    event_definition_id: UUID
    event_name: str | None = None
    resolved_cap_number: int | None = None
    period_number: int | None = None
    needs_review: bool | None = None
    is_lead_to_goal: bool | None = None
    review_reasons: list[str] | None = None
    candidate_lineup_ids: list[EvalDraftCandidate] | None = None


class EvalDraftAnchor(CamelCaseModel):
    """Only the draft anchor fields the scorer needs."""

    video_time_sec: float
    type: str
    period_number: int | None = None
    needs_review: bool | None = None
    evidence: str | None = None


class EvalDraft(CamelCaseModel):
    """Lenient view of a ``VideoAnalysisDraft`` JSON file, tolerant of older/newer versions."""

    events: list[EvalDraftEvent] = Field(default_factory=list)
    time_anchors: list[EvalDraftAnchor] = Field(default_factory=list)
