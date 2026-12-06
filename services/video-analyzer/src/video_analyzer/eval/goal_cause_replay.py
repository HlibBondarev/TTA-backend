"""Offline scoring of goal back-tracking answers against the ground truth (#213).

The replay reads a run's ``verifier/goal_causes.json`` and the full-match ground truth and costs
nothing (no API calls). A back-tracked cause is correct when a ground-truth ``isLeadToGoal``
label with the same event definition lies within the tolerance of the cause time; each label is
matched at most once, nearest pairs first.

* **Precision** is over the ``created`` causes, the ones back-tracking added to the timeline.
* **Recall** is over the ground-truth ``isLeadToGoal`` labels, found by a ``created`` or a
  ``confirmed`` cause; ``Assist`` recall is reported on its own.
* **Box coverage** counts the ``created`` causes that carry an actor box (#213). Artifacts
  written before #213 have no box, so their coverage is 0.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID

from video_analyzer.eval.schema import FullMatchGroundTruth, GroundTruthEvent, parse_labels
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.verifier.models import GoalCauseStatus

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import GoalCauseArtifactRecord, GoalCausesArtifact

DEFAULT_GOAL_CAUSE_TOLERANCE_SEC: float = 5.0
"""Largest distance between a back-tracked cause and its ground-truth label."""
ASSIST_DEFINITION_ID: UUID = wp.ASSIST
"""The ``Assist`` definition, whose recall is reported on its own."""
_RESOLVED_STATUSES: frozenset[str] = frozenset(
    {GoalCauseStatus.CREATED.value, GoalCauseStatus.CONFIRMED.value}
)
_RATIO_DIGITS: int = 4


@dataclass(frozen=True, slots=True)
class TruthLabel:
    """One ground-truth ``isLeadToGoal`` label."""

    video_time_sec: float
    event_definition_id: UUID
    short_name: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "videoTimeSec": self.video_time_sec,
            "eventDefinitionId": str(self.event_definition_id),
            "shortName": self.short_name,
        }

    def render(self) -> str:
        return f"{self.short_name or self.event_definition_id} @ {self.video_time_sec:.2f}s"


@dataclass(frozen=True, slots=True)
class GoalCauseRow:
    """One back-tracked goal: its answer and the ground-truth label the cause matched."""

    goal_video_time_sec: float
    status: str
    cause_prompt_code: str | None
    cause_video_time_sec: float | None
    confidence: float | None
    has_actor_box: bool
    matched: TruthLabel | None

    @property
    def is_resolved(self) -> bool:
        """The answer named a cause back-tracking created or confirmed."""
        return self.status in _RESOLVED_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "goalVideoTimeSec": self.goal_video_time_sec,
            "status": self.status,
            "causePromptCode": self.cause_prompt_code,
            "causeVideoTimeSec": self.cause_video_time_sec,
            "confidence": self.confidence,
            "hasActorBox": self.has_actor_box,
            "matchedLabel": None if self.matched is None else self.matched.to_dict(),
        }

    def render(self) -> str:
        cause = "-"
        if self.cause_prompt_code is not None:
            time_text = "?" if self.cause_video_time_sec is None else f"{self.cause_video_time_sec}"
            cause = f"{self.cause_prompt_code} @ {time_text}s"
        verdict = ""
        if self.is_resolved:
            verdict = f" -> {self.matched.render()}" if self.matched else " -> MISS"
        box = " [box]" if self.has_actor_box else ""
        return f"  goal {self.goal_video_time_sec:>8.2f}s  {self.status:<14} {cause}{box}{verdict}"


@dataclass(frozen=True, slots=True)
class GoalCauseReplay:
    """Scores of one ``goal_causes.json`` against the ground truth."""

    tolerance_sec: float
    rows: tuple[GoalCauseRow, ...]
    truth: tuple[TruthLabel, ...]
    status_counts: dict[str, int] = field(default_factory=dict)

    @property
    def created(self) -> tuple[GoalCauseRow, ...]:
        return tuple(row for row in self.rows if row.status == GoalCauseStatus.CREATED.value)

    @property
    def created_correct(self) -> int:
        return sum(1 for row in self.created if row.matched is not None)

    @property
    def created_with_box(self) -> int:
        return sum(1 for row in self.created if row.has_actor_box)

    @property
    def recalled(self) -> tuple[TruthLabel, ...]:
        return tuple(row.matched for row in self.rows if row.matched is not None)

    @property
    def assist_truth(self) -> int:
        return sum(1 for label in self.truth if label.event_definition_id == ASSIST_DEFINITION_ID)

    @property
    def assist_recalled(self) -> int:
        return sum(
            1 for label in self.recalled if label.event_definition_id == ASSIST_DEFINITION_ID
        )

    def to_dict(self) -> dict[str, Any]:
        created = len(self.created)
        return {
            "toleranceSec": self.tolerance_sec,
            "goals": len(self.rows),
            "statusCounts": dict(self.status_counts),
            "createdPrecision": _ratio_dict(self.created_correct, created),
            "leadToGoalRecall": _ratio_dict(len(self.recalled), len(self.truth)),
            "assistRecall": _ratio_dict(self.assist_recalled, self.assist_truth),
            "createdWithActorBox": _ratio_dict(self.created_with_box, created),
            "perGoal": [row.to_dict() for row in self.rows],
            "missedLabels": [label.to_dict() for label in self._missed()],
        }

    def render_lines(self) -> list[str]:
        """Human-readable report lines."""
        counts = ", ".join(f"{status}={count}" for status, count in self.status_counts.items())
        created = len(self.created)
        lines = [
            f"Goal back-tracking replay (tolerance {self.tolerance_sec:g}s)",
            f"Back-tracked goals: {len(self.rows)} ({counts})",
            f"Created-cause precision: {_ratio_text(self.created_correct, created)}",
            "isLeadToGoal recall (created + confirmed): "
            f"{_ratio_text(len(self.recalled), len(self.truth))}",
            f"Assist recall: {_ratio_text(self.assist_recalled, self.assist_truth)}",
            f"Created causes with an actor box: {_ratio_text(self.created_with_box, created)}",
            "Per goal:",
        ]
        lines.extend(row.render() for row in self.rows)
        missed = self._missed()
        if missed:
            lines.append("Missed isLeadToGoal labels:")
            lines.extend(f"  {label.render()}" for label in missed)
        return lines

    def _missed(self) -> list[TruthLabel]:
        recalled = {id(label) for label in self.recalled}
        return [label for label in self.truth if id(label) not in recalled]


def load_goal_causes(debug_dir: Path) -> GoalCausesArtifact:
    """Read ``<debug_dir>/verifier/goal_causes.json``.

    Raises:
        OSError: When the file cannot be read.
        pydantic.ValidationError: When the file is not a valid goal-causes artifact.
    """
    from video_analyzer.debug.models import GoalCausesArtifact, goal_causes_path

    text = goal_causes_path(debug_dir).read_text(encoding="utf-8")
    return GoalCausesArtifact.model_validate_json(text)


def load_full_match_truth(labels_path: Path) -> FullMatchGroundTruth:
    """Read a full-match ground-truth file.

    Raises:
        OSError: When the file cannot be read.
        ValueError: When it is malformed or not a full-match ground truth.
    """
    labels = parse_labels(labels_path.read_text(encoding="utf-8"))
    if not isinstance(labels, FullMatchGroundTruth):
        raise ValueError(f"{labels_path} is not a full-match ground truth file.")
    return labels


def lead_to_goal_labels(truth: FullMatchGroundTruth) -> tuple[TruthLabel, ...]:
    """The ground truth's ``isLeadToGoal`` labels, in time order."""
    labels = (_truth_label(event) for event in truth.ground_truth_events if event.is_lead_to_goal)
    return tuple(sorted(labels, key=lambda label: label.video_time_sec))


def replay_goal_causes(
    artifact: GoalCausesArtifact,
    truth: FullMatchGroundTruth,
    tolerance_sec: float = DEFAULT_GOAL_CAUSE_TOLERANCE_SEC,
) -> GoalCauseReplay:
    """Score every back-tracked goal of ``artifact`` against ``truth``.

    Args:
        artifact: A run's ``verifier/goal_causes.json``.
        truth: The full-match ground truth.
        tolerance_sec: Largest cause-to-label distance of a match.

    Returns:
        The per-goal rows and the precision, recall and box coverage scores.
    """
    records = sorted(artifact.goal_causes, key=lambda record: record.goal_video_time_sec)
    labels = lead_to_goal_labels(truth)
    matches = _match_causes(records, labels, tolerance_sec)
    rows = tuple(_row(record, matches.get(index)) for index, record in enumerate(records))
    counts = Counter(str(record.status) for record in records)
    status_counts = {status.value: counts.get(status.value, 0) for status in GoalCauseStatus}
    return GoalCauseReplay(tolerance_sec, rows, labels, status_counts)


def _match_causes(
    records: Sequence[GoalCauseArtifactRecord],
    labels: Sequence[TruthLabel],
    tolerance_sec: float,
) -> dict[int, TruthLabel]:
    """Created or confirmed causes matched one-to-one to labels, nearest pairs first."""
    pairs = sorted(
        (abs(record.cause_video_time_sec - label.video_time_sec), record_index, label_index)
        for record_index, record in enumerate(records)
        if _is_scorable(record)
        for label_index, label in enumerate(labels)
        if label.event_definition_id == record.cause_event_definition_id
        and abs(record.cause_video_time_sec - label.video_time_sec) <= tolerance_sec
    )
    matches: dict[int, TruthLabel] = {}
    used_labels: set[int] = set()
    for _, record_index, label_index in pairs:
        if record_index in matches or label_index in used_labels:
            continue
        matches[record_index] = labels[label_index]
        used_labels.add(label_index)
    return matches


def _is_scorable(record: GoalCauseArtifactRecord) -> bool:
    return (
        str(record.status) in _RESOLVED_STATUSES
        and record.cause_video_time_sec is not None
        and record.cause_event_definition_id is not None
    )


def _row(record: GoalCauseArtifactRecord, matched: TruthLabel | None) -> GoalCauseRow:
    return GoalCauseRow(
        goal_video_time_sec=record.goal_video_time_sec,
        status=str(record.status),
        cause_prompt_code=record.cause_prompt_code,
        cause_video_time_sec=record.cause_video_time_sec,
        confidence=record.confidence,
        has_actor_box=record.actor_bbox_normalized is not None,
        matched=matched,
    )


def _truth_label(event: GroundTruthEvent) -> TruthLabel:
    return TruthLabel(event.video_time_sec, event.event_definition_id, event.short_name)


def _ratio_dict(numerator: int, denominator: int) -> dict[str, Any]:
    ratio = round(numerator / denominator, _RATIO_DIGITS) if denominator else None
    return {"count": numerator, "total": denominator, "ratio": ratio}


def _ratio_text(numerator: int, denominator: int) -> str:
    if not denominator:
        return f"{numerator}/0 (n/a)"
    return f"{numerator}/{denominator} ({numerator / denominator:.1%})"
