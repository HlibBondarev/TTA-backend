"""Offline replay of the #183 refined actor matching on persisted Pass 2 per-frame evidence.

The replay never calls a model or a detector. For every draft event with a Pass 2 debug record,
it re-runs :func:`~video_analyzer.pass2.refined_matching.refine_match` on the record's
``frameEvidence`` block and compares the refined pick with the single-frame baseline pick.

The record's ``ocr`` block belongs to the final pick (``matchedTracklet``). With refinement off
that is the single-frame pick; with it on, the single-frame pick is persisted separately as
``singleFrameTrackId``. A pick is scored only with the OCR of its own tracklet:

* **Baseline top-1**: the single-frame pick's OCR cap is in the ``capNumber`` /
  ``capNumberCandidates`` of a labelled event of the same definition within the tolerance. A
  missing cap read (OCR ran, no cap) and a missing pick count as wrong; a single-frame pick
  that was never OCR'd (``ocr`` is ``null``, or refinement replaced it live) is unscored.
* **Refined top-1** applies the live acceptance rule (a best score below ``MIN_REFINED_SCORE``
  keeps the single-frame pick) and is known only where the refined tracklet was the one OCR'd.
  Any other pick has no OCR offline and is unscored rather than guessed.
* Labels without an accepted cap leave both picks unscored but still count for the
  **event-time error**: distance from the Pass 1 time and from the refined time to the label.

Records written before #183 have no ``frameEvidence``; such events are reported as
``NO_FRAME_EVIDENCE`` and make the replay incomplete instead of failing it. Role-attributed
goalkeeper events (#180) never run actor matching and are skipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from video_analyzer.eval.full_match import Ratio
from video_analyzer.eval.period_replay import validate_draft
from video_analyzer.eval.schema import FullMatchGroundTruth, GroundTruthEvent
from video_analyzer.pass2.refined_matching import (
    MIN_REFINED_SCORE,
    FrameEvidence,
    RefinedMatch,
    refine_match,
)

DEFAULT_TOLERANCE_SEC: float = 5.0

STATUS_REFINED = "REFINED"
STATUS_NO_RECORD = "NO_PASS2_RECORD"
STATUS_NO_FRAME_EVIDENCE = "NO_FRAME_EVIDENCE"
STATUS_INVALID_FRAME_EVIDENCE = "INVALID_FRAME_EVIDENCE"
STATUS_GOALKEEPER_ROLE = "GOALKEEPER_ROLE"
_INCOMPLETE_STATUSES = frozenset(
    {STATUS_NO_RECORD, STATUS_NO_FRAME_EVIDENCE, STATUS_INVALID_FRAME_EVIDENCE}
)

_FRAME_EVIDENCE_KEY = "frameEvidence"
_TRACK_ID_KEY = "trackId"
_SINGLE_FRAME_TRACK_ID_KEY = "singleFrameTrackId"
_TIME_DIGITS = 3


@dataclass(frozen=True, slots=True)
class LabelMatch:
    """Labelled events of the same definition near a draft event."""

    nearest_time_sec: float
    accepted_caps: frozenset[int]


@dataclass(frozen=True, slots=True)
class PickProvenance:
    """Single-frame pick of a Pass 2 record and the tracklet its OCR result belongs to."""

    baseline_track_id: int | None = None
    ocr_track_id: int | None = None
    ocr_cap: int | None = None
    ocr_ran: bool = False
    """The record has an ``ocr`` block. It is ``null`` when OCR was skipped (no usable crops,
    blocked or failed resolver call), which is not the same as OCR reading no cap."""

    def cap_of(self, track_id: int | None) -> tuple[bool, int | None]:
        """``(was_ocred, cap)`` of ``track_id``; only the final pick's tracklet can be OCR'd."""
        if not self.ocr_ran or track_id != self.ocr_track_id:
            return False, None
        return True, self.ocr_cap


_NO_PICKS = PickProvenance()


@dataclass(frozen=True, slots=True)
class RefinementRow:
    """Baseline vs refined actor pick of one draft event."""

    event_index: int
    event_name: str
    status: str
    pass1_time_sec: float
    is_shot: bool = False
    auto_confirmed: bool = False
    picks: PickProvenance = _NO_PICKS
    refined: RefinedMatch | None = None
    label: LabelMatch | None = None

    @property
    def evaluated(self) -> bool:
        return self.status == STATUS_REFINED

    @property
    def has_baseline(self) -> bool:
        """A field-event Pass 2 record exists, so the single-frame pick can be scored."""
        return self.status not in (STATUS_NO_RECORD, STATUS_GOALKEEPER_ROLE)

    @property
    def baseline_track_id(self) -> int | None:
        return self.picks.baseline_track_id

    @property
    def baseline_cap(self) -> int | None:
        return self.picks.cap_of(self.baseline_track_id)[1]

    @property
    def refined_track_id(self) -> int | None:
        """The refined pick under the live rule: a weak or missing pick keeps the baseline."""
        best = self.refined.best if self.refined is not None else None
        if best is None or best.score < MIN_REFINED_SCORE:
            return self.baseline_track_id
        return best.track_id

    @property
    def changed(self) -> bool:
        """The refined pick differs from the baseline pick (a new pick or a different one)."""
        return self.evaluated and self.refined_track_id != self.baseline_track_id

    @property
    def baseline_correct(self) -> bool | None:
        """``None`` for rows without a field-event baseline (no record, goalkeeper role)."""
        if not self.has_baseline:
            return None
        return self._pick_correct(self.baseline_track_id)

    @property
    def refined_correct(self) -> bool | None:
        """Known only when the refined pick's own tracklet was OCR'd."""
        if not self.evaluated:
            return None
        return self._pick_correct(self.refined_track_id)

    def _pick_correct(self, track_id: int | None) -> bool | None:
        """``None`` when unlabelled, cap-less or never OCR'd.

        ``False`` when there is no pick at all (a known miss of the matcher) or when OCR ran on
        the pick but read no accepted cap.
        """
        if self.label is None or not self.label.accepted_caps:
            return None
        if track_id is None:
            return False
        was_ocred, cap = self.picks.cap_of(track_id)
        if not was_ocred:
            return None
        return cap is not None and cap in self.label.accepted_caps

    @property
    def refined_time_sec(self) -> float | None:
        return self.refined.time.refined_time_sec if self.refined is not None else None

    @property
    def time_error_before(self) -> float | None:
        if self.label is None or not self.evaluated:
            return None
        return abs(self.pass1_time_sec - self.label.nearest_time_sec)

    @property
    def time_error_after(self) -> float | None:
        refined_time = self.refined_time_sec
        if self.label is None or refined_time is None:
            return None
        return abs(refined_time - self.label.nearest_time_sec)

    @property
    def carrier_decisive(self) -> bool:
        return self.refined is not None and self.refined.carrier_decisive

    def render(self) -> str:
        head = f"e{self.event_index:02d} {self.event_name} {self.pass1_time_sec:.1f}s"
        if not self.evaluated:
            return f"{head} -> {self.status}"
        verdict = {True: "correct", False: "wrong", None: "unlabelled"}[self.baseline_correct]
        refined_time = self.refined_time_sec or self.pass1_time_sec
        source = self.refined.time.source if self.refined is not None else ""
        pick = "changed" if self.changed else "same"
        decisive = ", carrier decisive" if self.carrier_decisive else ""
        return (
            f"{head} baseline T{self.baseline_track_id} #{self.baseline_cap} ({verdict}) -> "
            f"refined T{self.refined_track_id} ({pick}) at {refined_time:.2f}s "
            f"[{source}]{decisive}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "eventName": self.event_name,
            "status": self.status,
            "pass1TimeSec": self.pass1_time_sec,
            "isShot": self.is_shot,
            "autoConfirmed": self.auto_confirmed,
            "baselineTrackId": self.baseline_track_id,
            "baselineCapNumber": self.baseline_cap,
            "baselineCorrect": self.baseline_correct,
            "refinedTrackId": self.refined_track_id,
            "pickChanged": self.changed,
            "refinedCorrect": self.refined_correct,
            "labelTimeSec": self.label.nearest_time_sec if self.label else None,
            "timeErrorBeforeSec": _rounded(self.time_error_before),
            "timeErrorAfterSec": _rounded(self.time_error_after),
            "refinedMatch": self.refined.to_dict() if self.refined is not None else None,
        }


@dataclass(slots=True)
class ActorRefinementReplay:
    """Per-event baseline vs refined picks and their summary metrics."""

    rows: list[RefinementRow] = field(default_factory=list)
    scored: bool = False

    @property
    def evaluated_rows(self) -> list[RefinementRow]:
        return [row for row in self.rows if row.evaluated]

    @property
    def incomplete_rows(self) -> list[RefinementRow]:
        return [row for row in self.rows if row.status in _INCOMPLETE_STATUSES]

    @property
    def complete(self) -> bool:
        return not self.incomplete_rows

    @property
    def changed_rows(self) -> list[RefinementRow]:
        return [row for row in self.evaluated_rows if row.changed]

    @property
    def baseline_accuracy(self) -> Ratio:
        """Single-frame top-1 over every field event with a Pass 2 record."""
        return _accuracy(row.baseline_correct for row in self.rows if row.has_baseline)

    @property
    def baseline_evaluated_accuracy(self) -> Ratio:
        """Single-frame top-1 on the events the refinement evaluated (same denominator)."""
        return _accuracy(row.baseline_correct for row in self.evaluated_rows)

    @property
    def refined_known_accuracy(self) -> Ratio:
        return _accuracy(row.refined_correct for row in self.evaluated_rows)

    @property
    def mean_time_error_before(self) -> float | None:
        return _mean(row.time_error_before for row in self.evaluated_rows)

    @property
    def mean_time_error_after(self) -> float | None:
        return _mean(row.time_error_after for row in self.evaluated_rows)

    def to_dict(self) -> dict[str, Any]:
        baseline, refined = self.baseline_accuracy, self.refined_known_accuracy
        evaluated = self.evaluated_rows
        return {
            "complete": self.complete,
            "incompleteEventIndices": [row.event_index for row in self.incomplete_rows],
            "evaluatedEvents": len(evaluated),
            "pickChangedEventIndices": [row.event_index for row in self.changed_rows],
            "autoConfirmPickChangedEventIndices": [
                row.event_index for row in self.changed_rows if row.auto_confirmed
            ],
            "carrierDecisiveShotEventIndices": [
                row.event_index for row in evaluated if row.is_shot and row.carrier_decisive
            ],
            "baselineTop1Accuracy": baseline.value if self.scored else None,
            "baselineTop1Correct": baseline.numerator if self.scored else None,
            "baselineTop1Labelled": baseline.denominator if self.scored else None,
            "baselineTop1EvaluatedAccuracy": (
                self.baseline_evaluated_accuracy.value if self.scored else None
            ),
            "refinedTop1KnownAccuracy": refined.value if self.scored else None,
            "refinedTop1KnownCorrect": refined.numerator if self.scored else None,
            "refinedTop1Known": refined.denominator if self.scored else None,
            "meanTimeErrorBeforeSec": _rounded(self.mean_time_error_before),
            "meanTimeErrorAfterSec": _rounded(self.mean_time_error_after),
            "rows": [row.to_dict() for row in self.rows],
        }

    def render_lines(self) -> list[str]:
        """Human-readable report lines."""
        lines = [
            "Refined actor matching replay (#183, provisional thresholds)",
            f"  Evaluated events: {len(self.evaluated_rows)} "
            f"(pick changed on {len(self.changed_rows)})",
        ]
        if self.scored:
            lines.extend(
                (
                    f"  Baseline top-1 (all records): {self.baseline_accuracy.render()}",
                    f"  Baseline top-1 (evaluated):   {self.baseline_evaluated_accuracy.render()}",
                    f"  Refined top-1 (known):       {self.refined_known_accuracy.render()} "
                    "(picks without an OCR read of their own tracklet are unscored)",
                    "  Mean event-time error: "
                    f"{_render_sec(self.mean_time_error_before)} -> "
                    f"{_render_sec(self.mean_time_error_after)}",
                )
            )
        lines.extend(f"    {row.render()}" for row in self.rows)
        return lines


def replay_actor_refinement(
    draft: dict[str, Any],
    records: Mapping[int, Mapping[str, Any]],
    *,
    truth: FullMatchGroundTruth | None = None,
    tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
) -> ActorRefinementReplay:
    """Re-run the refined actor matching on every draft event's persisted frame evidence.

    Args:
        draft: The analyzed draft; event ``i`` (0-based) is Pass 2 event ``i + 1``.
        records: Pass 2 debug records keyed by 1-based event index.
        truth: Ground truth used to score the picks and event times; ``None`` skips scoring.
        tolerance_sec: Time tolerance between a draft event and its labelled event.

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    labels = truth.ground_truth_events if truth is not None else ()
    replay = ActorRefinementReplay(scored=truth is not None)
    for position, item in enumerate(draft.get("events", [])):
        record = records.get(position + 1)
        label = _label_match(item, labels, tolerance_sec) if truth is not None else None
        replay.rows.append(_replay_row(position + 1, item, record, label))
    return replay


def _replay_row(
    event_index: int,
    item: Mapping[str, Any],
    record: Mapping[str, Any] | None,
    label: LabelMatch | None,
) -> RefinementRow:
    status, evidence = _record_evidence(record)
    picks = _NO_PICKS
    if record is not None and status != STATUS_GOALKEEPER_ROLE:
        picks = _record_picks(record)
    return RefinementRow(
        event_index=event_index,
        event_name=str(item.get("eventName") or "event"),
        status=status,
        pass1_time_sec=(
            evidence.hint.event_time_sec if evidence is not None else float(item["videoTimeSec"])
        ),
        is_shot=bool(item.get("isShot")),
        auto_confirmed=item.get("matchLineupId") is not None and not item.get("needsReview"),
        picks=picks,
        refined=refine_match(evidence) if evidence is not None else None,
        label=label,
    )


def _record_evidence(record: Mapping[str, Any] | None) -> tuple[str, FrameEvidence | None]:
    """Replay status of a record and its parsed frame evidence, when there is one."""
    if record is None:
        return STATUS_NO_RECORD, None
    if record.get("goalkeeperAttribution") is not None:
        return STATUS_GOALKEEPER_ROLE, None
    payload = record.get(_FRAME_EVIDENCE_KEY)
    if not isinstance(payload, Mapping):
        return STATUS_NO_FRAME_EVIDENCE, None
    try:
        return STATUS_REFINED, FrameEvidence.from_dict(payload)
    except ValueError:
        return STATUS_INVALID_FRAME_EVIDENCE, None


def _record_picks(record: Mapping[str, Any]) -> PickProvenance:
    """Single-frame pick and OCR provenance of a record.

    Records without ``singleFrameTrackId`` were written with refinement off (or before #183),
    so their final pick is the single-frame pick.
    """
    final_track_id = _final_track_id(record)
    baseline = final_track_id
    if _SINGLE_FRAME_TRACK_ID_KEY in record:
        baseline = _optional_int(record[_SINGLE_FRAME_TRACK_ID_KEY])
    return PickProvenance(
        baseline_track_id=baseline,
        ocr_track_id=final_track_id,
        ocr_cap=_ocr_cap(record),
        ocr_ran=isinstance(record.get("ocr"), Mapping),
    )


def _final_track_id(record: Mapping[str, Any]) -> int | None:
    matched = record.get("matchedTracklet")
    if not isinstance(matched, Mapping):
        return None
    return _optional_int(matched.get(_TRACK_ID_KEY))


def _ocr_cap(record: Mapping[str, Any]) -> int | None:
    ocr = record.get("ocr")
    if not isinstance(ocr, Mapping):
        return None
    return _optional_int(ocr.get("resolvedCapNumber"))


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def _label_match(
    item: Mapping[str, Any], labels: Sequence[GroundTruthEvent], tolerance_sec: float
) -> LabelMatch | None:
    """Labelled events of the draft event's definition within the tolerance, if any."""
    definition_id = UUID(str(item["eventDefinitionId"]))
    time_sec = float(item["videoTimeSec"])
    nearby = [
        label
        for label in labels
        if label.event_definition_id == definition_id
        and abs(label.video_time_sec - time_sec) <= tolerance_sec
    ]
    if not nearby:
        return None
    nearest = min(nearby, key=lambda label: abs(label.video_time_sec - time_sec))
    caps = frozenset(cap for label in nearby for cap in label.accepted_cap_numbers)
    return LabelMatch(nearest_time_sec=nearest.video_time_sec, accepted_caps=caps)


def _accuracy(verdicts: Any) -> Ratio:
    known = [verdict for verdict in verdicts if verdict is not None]
    return Ratio.of(sum(1 for verdict in known if verdict), len(known))


def _mean(values: Any) -> float | None:
    known = [value for value in values if value is not None]
    return sum(known) / len(known) if known else None


def _rounded(value: float | None) -> float | None:
    return round(value, _TIME_DIGITS) if value is not None else None


def _render_sec(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f} s"
