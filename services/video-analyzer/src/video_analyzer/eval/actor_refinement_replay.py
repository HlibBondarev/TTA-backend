"""Offline replay of the #183 refined actor matching on persisted Pass 2 per-frame evidence.

The replay never calls a model or a detector. For every draft event with a Pass 2 debug record,
it re-runs :func:`~video_analyzer.pass2.refined_matching.refine_match` on the record's
``frameEvidence`` block and compares the refined pick with the single-frame baseline pick
(``matchedTracklet``).

Scoring against a full-match ground truth:

* **Baseline top-1**: the baseline pick's OCR cap (``ocr.resolvedCapNumber``) is in the
  ``capNumber`` / ``capNumberCandidates`` of a labelled event of the same definition within the
  tolerance.
* **Refined top-1** is known only where the refined pick equals the baseline pick (same tracklet,
  same OCR). A changed pick has no OCR read offline, so it is reported as unscored rather than
  guessed.
* **Event-time error**: distance from the Pass 1 time and from the refined time to the label.

Records written before #183 have no ``frameEvidence``; such events are reported as
``NO_FRAME_EVIDENCE`` and make the replay incomplete instead of failing it. Role-attributed
goalkeeper events (#180) never run actor matching and are skipped.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from video_analyzer.eval.full_match import Ratio
from video_analyzer.eval.period_replay import validate_draft
from video_analyzer.eval.schema import FullMatchGroundTruth, GroundTruthEvent
from video_analyzer.pass2.refined_matching import FrameEvidence, RefinedMatch, refine_match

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
_TIME_DIGITS = 3


@dataclass(frozen=True, slots=True)
class LabelMatch:
    """Labelled events of the same definition near a draft event."""

    nearest_time_sec: float
    accepted_caps: frozenset[int]


@dataclass(frozen=True, slots=True)
class RefinementRow:
    """Baseline vs refined actor pick of one draft event."""

    event_index: int
    event_name: str
    status: str
    pass1_time_sec: float
    is_shot: bool = False
    auto_confirmed: bool = False
    baseline_track_id: int | None = None
    baseline_cap: int | None = None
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
    def refined_track_id(self) -> int | None:
        return self.refined.track_id if self.refined is not None else None

    @property
    def changed(self) -> bool:
        """The refined pick differs from the baseline pick (a new pick or a different one)."""
        return self.evaluated and self.refined_track_id != self.baseline_track_id

    @property
    def baseline_correct(self) -> bool | None:
        """``None`` when unlabelled; ``False`` when labelled but no cap was read."""
        if self.label is None:
            return None
        return self.baseline_cap is not None and self.baseline_cap in self.label.accepted_caps

    @property
    def refined_correct(self) -> bool | None:
        """Known only when the refined pick keeps the baseline tracklet (and its OCR)."""
        if not self.evaluated or self.changed:
            return None
        return self.baseline_correct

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
            lines.append(f"  Baseline top-1 (all records): {self.baseline_accuracy.render()}")
            lines.append(
                f"  Baseline top-1 (evaluated):   {self.baseline_evaluated_accuracy.render()}"
            )
            lines.append(
                f"  Refined top-1 (known):       {self.refined_known_accuracy.render()} "
                f"({len(self.changed_rows)} changed pick(s) need OCR and are unscored)"
            )
            lines.append(
                "  Mean event-time error: "
                f"{_render_sec(self.mean_time_error_before)} -> "
                f"{_render_sec(self.mean_time_error_after)}"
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
    base = RefinementRow(
        event_index=event_index,
        event_name=str(item.get("eventName") or "event"),
        status=STATUS_NO_RECORD,
        pass1_time_sec=float(item["videoTimeSec"]),
        is_shot=bool(item.get("isShot")),
        auto_confirmed=item.get("matchLineupId") is not None and not item.get("needsReview"),
        label=label,
    )
    if record is None:
        return base
    if record.get("goalkeeperAttribution") is not None:
        return replace(base, status=STATUS_GOALKEEPER_ROLE)
    base = replace(
        base, baseline_track_id=_baseline_track_id(record), baseline_cap=_baseline_cap(record)
    )
    payload = record.get(_FRAME_EVIDENCE_KEY)
    if not isinstance(payload, Mapping):
        return replace(base, status=STATUS_NO_FRAME_EVIDENCE)
    try:
        evidence = FrameEvidence.from_dict(payload)
    except ValueError:
        return replace(base, status=STATUS_INVALID_FRAME_EVIDENCE)
    return replace(
        base,
        status=STATUS_REFINED,
        pass1_time_sec=evidence.hint.event_time_sec,
        refined=refine_match(evidence),
    )


def _baseline_track_id(record: Mapping[str, Any]) -> int | None:
    matched = record.get("matchedTracklet")
    if not isinstance(matched, Mapping) or matched.get(_TRACK_ID_KEY) is None:
        return None
    return int(matched[_TRACK_ID_KEY])


def _baseline_cap(record: Mapping[str, Any]) -> int | None:
    ocr = record.get("ocr")
    if not isinstance(ocr, Mapping) or ocr.get("resolvedCapNumber") is None:
        return None
    return int(ocr["resolvedCapNumber"])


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
