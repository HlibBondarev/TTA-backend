"""Actor-track labels of one Pass 2 rerun and the OCR-free actor scoring built on them (#206).

A label file maps a 1-based Pass 2 event index to the track id of the true actor, or to ``null``
when the true actor has no track in that window::

    {"schemaVersion": 1, "jobId": "<jobId of the rerun>", "labels": {"1": 12, "2": null}}

Track ids are assigned by the tracker of one run, so a file is only valid for the ``jobId`` it
names. :func:`require_matching_run` refuses every other run instead of silently mis-scoring it.
The file itself is local (``eval_labels/`` is gitignored).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from video_analyzer.eval.actor_refinement_replay import ActorRefinementReplay, RefinementRow
from video_analyzer.eval.full_match import Ratio
from video_analyzer.eval.pass2_run import Pass2RunManifest

ACTOR_TRACK_LABELS_SCHEMA_VERSION = 1
_KEY_SCHEMA = "schemaVersion"
_KEY_JOB_ID = "jobId"
_KEY_LABELS = "labels"


class ActorTrackLabelError(ValueError):
    """Raised when a label file is malformed or belongs to another Pass 2 run."""


@dataclass(frozen=True, slots=True)
class ActorTrackLabels:
    """Validated labels: ``event index -> true track id`` (``None``: actor not tracked)."""

    job_id: UUID
    labels: Mapping[int, int | None]


def load_actor_track_labels(path: Path) -> ActorTrackLabels:
    """Read and validate a label file.

    Raises:
        ActorTrackLabelError: On unreadable JSON, an unsupported schema version, a missing or
            invalid ``jobId``, or a label that is not ``eventIndex -> non-negative int | null``.
    """
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ActorTrackLabelError(f"Cannot read actor-track labels {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ActorTrackLabelError(f"Actor-track labels {path} must be a JSON object.")
    if payload.get(_KEY_SCHEMA) != ACTOR_TRACK_LABELS_SCHEMA_VERSION:
        raise ActorTrackLabelError(
            f"Actor-track labels {path} have unsupported {_KEY_SCHEMA} "
            f"{payload.get(_KEY_SCHEMA)!r} (expected {ACTOR_TRACK_LABELS_SCHEMA_VERSION})."
        )
    return ActorTrackLabels(
        job_id=_parse_job_id(payload.get(_KEY_JOB_ID), path),
        labels=_parse_labels(payload.get(_KEY_LABELS), path),
    )


def _parse_job_id(value: object, path: Path) -> UUID:
    try:
        return UUID(str(value))
    except ValueError as exc:
        raise ActorTrackLabelError(
            f"Actor-track labels {path} need the {_KEY_JOB_ID} of the run they were made on."
        ) from exc


def _parse_labels(raw: object, path: Path) -> dict[int, int | None]:
    if not isinstance(raw, dict):
        raise ActorTrackLabelError(f"'{_KEY_LABELS}' in {path} must be an object.")
    labels: dict[int, int | None] = {}
    for key, value in raw.items():
        index, track_id = _parse_label(key, value, path)
        if index in labels:
            raise ActorTrackLabelError(f"Event {index} is labelled more than once in {path}.")
        labels[index] = track_id
    return labels


def _parse_label(key: object, value: object, path: Path) -> tuple[int, int | None]:
    try:
        index = int(str(key))
    except ValueError:
        index = 0
    if index < 1:
        raise ActorTrackLabelError(f"Label key {key!r} in {path} is not a 1-based event index.")
    if value is None:
        return index, None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ActorTrackLabelError(
            f"Label of event {index} in {path} must be a non-negative track id or null."
        )
    return index, value


def require_matching_run(
    labels: ActorTrackLabels,
    *,
    draft_job_id: object,
    manifest: Pass2RunManifest | None,
) -> None:
    """Refuse labels made on another Pass 2 run.

    The draft's ``jobId`` must equal the labels' ``jobId``, and the debug directory must carry
    a run manifest (every ``replay-pass2`` output does) with the same ``jobId``.

    Raises:
        ActorTrackLabelError: On any mismatch, or when the draft carries no valid ``jobId``.
    """
    try:
        draft_id = UUID(str(draft_job_id))
    except ValueError as exc:
        raise ActorTrackLabelError("The draft has no valid jobId to bind the labels to.") from exc
    if draft_id != labels.job_id:
        raise ActorTrackLabelError(
            f"Labels belong to job {labels.job_id}, but the draft is job {draft_id}; track ids "
            "differ between runs."
        )
    if manifest is None:
        raise ActorTrackLabelError(
            "The debug directory has no Pass 2 run manifest, so its records cannot be bound "
            f"to job {labels.job_id}; score the output of a replay-pass2 run."
        )
    if manifest.job_id != labels.job_id:
        raise ActorTrackLabelError(
            f"Labels belong to job {labels.job_id}, but the debug directory holds job "
            f"{manifest.job_id}."
        )


@dataclass(frozen=True, slots=True)
class ActorTrackRow:
    """True track id against the baseline and refined picks of one event."""

    event_index: int
    true_track_id: int
    baseline_track_id: int | None
    refined_track_id: int | None
    baseline_scored: bool
    refined_scored: bool

    @property
    def baseline_correct(self) -> bool | None:
        return self.baseline_track_id == self.true_track_id if self.baseline_scored else None

    @property
    def refined_correct(self) -> bool | None:
        return self.refined_track_id == self.true_track_id if self.refined_scored else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "trueTrackId": self.true_track_id,
            "baselineTrackId": self.baseline_track_id,
            "refinedTrackId": self.refined_track_id,
            "baselineCorrect": self.baseline_correct,
            "refinedCorrect": self.refined_correct,
        }


@dataclass(frozen=True, slots=True)
class ActorTrackScore:
    """OCR-free top-1 accuracy of the baseline and refined picks against track labels."""

    rows: tuple[ActorTrackRow, ...]
    untracked_events: tuple[int, ...]
    """Labelled ``null`` (true actor not tracked): excluded from both accuracies."""
    unscorable_events: tuple[int, ...]
    """Labelled with a track, but the event has no field-event record to score."""
    unknown_events: tuple[int, ...]
    """Labelled events that do not exist in the draft."""

    @property
    def baseline(self) -> Ratio:
        return _ratio(row.baseline_correct for row in self.rows)

    @property
    def refined(self) -> Ratio:
        return _ratio(row.refined_correct for row in self.rows)

    def to_dict(self) -> dict[str, Any]:
        baseline, refined = self.baseline, self.refined
        return {
            "baselineTop1Accuracy": baseline.value,
            "baselineTop1Correct": baseline.numerator,
            "baselineTop1Labelled": baseline.denominator,
            "refinedTop1Accuracy": refined.value,
            "refinedTop1Correct": refined.numerator,
            "refinedTop1Labelled": refined.denominator,
            "untrackedEventIndices": list(self.untracked_events),
            "unscorableEventIndices": list(self.unscorable_events),
            "unknownEventIndices": list(self.unknown_events),
            "rows": [row.to_dict() for row in self.rows],
        }

    def render_lines(self) -> list[str]:
        """Human-readable report lines."""
        return [
            "Actor-track labels (OCR-free)",
            f"  Baseline top-1: {self.baseline.render()}",
            f"  Refined top-1:  {self.refined.render()}",
            f"  Labelled untracked (excluded): {len(self.untracked_events)}; "
            f"unscorable: {len(self.unscorable_events)}; unknown events: "
            f"{len(self.unknown_events)}",
        ]


def score_actor_tracks(replay: ActorRefinementReplay, labels: ActorTrackLabels) -> ActorTrackScore:
    """Score the replay's baseline and refined picks against the true track ids."""
    by_index = {row.event_index: row for row in replay.rows}
    rows: list[ActorTrackRow] = []
    untracked: list[int] = []
    unscorable: list[int] = []
    unknown: list[int] = []
    for index, true_track in sorted(labels.labels.items()):
        row = by_index.get(index)
        if row is None:
            unknown.append(index)
        elif true_track is None:
            untracked.append(index)
        elif not row.has_baseline:
            unscorable.append(index)
        else:
            rows.append(_track_row(row, true_track))
    return ActorTrackScore(tuple(rows), tuple(untracked), tuple(unscorable), tuple(unknown))


def _track_row(row: RefinementRow, true_track: int) -> ActorTrackRow:
    return ActorTrackRow(
        event_index=row.event_index,
        true_track_id=true_track,
        baseline_track_id=row.baseline_track_id,
        refined_track_id=row.refined_track_id,
        baseline_scored=True,
        refined_scored=row.evaluated,
    )


def _ratio(verdicts: Iterable[bool | None]) -> Ratio:
    known = [verdict for verdict in verdicts if verdict is not None]
    return Ratio.of(sum(1 for verdict in known if verdict), len(known))
