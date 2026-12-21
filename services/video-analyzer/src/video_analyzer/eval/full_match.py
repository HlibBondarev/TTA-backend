"""Offline scoring of a draft against full-match ground truth (no network, no API calls).

Event matching modes
--------------------
* ``mapped``: draft events are paired with ground-truth events through the coach's
  ``v3ModelComparisons[].draftEventId`` mapping. Rows marked ``isFalsePositive`` and draft events
  absent from the mapping are unmatched.
* ``time``: one-to-one greedy matching by time within the tolerance, in two passes. Pass 1 pairs
  only events with the same ``eventDefinitionId`` (closest ``abs(dt)`` first, ties broken by draft
  index then ground-truth index). Pass 2 pairs the remaining draft and ground-truth events by
  time regardless of type, so a misclassified event still counts for ``real_event_precision``
  and ``any_label_recall``.

  Migration note (#234): ``time`` mode used to be a single pure-time pass. A closer wrong-type
  neighbour could then steal an exact-type match (e.g. a ``Goal`` released 0.25 s after the
  labeled ``Assist`` took the ``Assist`` label and left the ``Assist`` row 4 s away from the
  ``Goal`` label). Exact-type metrics in ``time`` mode are therefore not directly comparable with
  reports produced before #234; re-score older drafts offline for apples-to-apples numbers.

Event metrics (a "row" is one draft event; every ratio's denominator is shown in the report)
------------------------------------------------------------------------------------------
* ``exact_row_level`` = rows matched to a ground-truth event with the same
  ``eventDefinitionId`` / rows.
* ``exact_strict`` = exact rows whose ``abs(dt) <= tolerance`` / rows.
* ``exact_recall`` = exact rows / ground-truth events.
* ``real_event_precision`` = matched rows / rows; ``any_label_recall`` = matched rows / events.
* ``exact_by_period`` groups rows by ground-truth period (the matched event's period, the
  mapping's period for false-positive rows, else the labeled period containing the draft time).
* ``period_label`` = rows whose draft ``periodNumber`` equals that ground-truth period / rows.
* ``by_type``: per ``eventDefinitionId``, exact-type ``precision`` = exact rows of the type /
  rows predicted as the type, and ``recall`` = exact rows of the type / ground-truth events of
  the type. Sorted by labeled count, then predicted count (both descending), then display name.
* ``auto_confirm_precision`` = auto-confirmed rows (``needsReview`` is false) that are exact and
  whose cap is accepted (when the label has one) / **all** auto-confirmed rows.
* ``cap_accuracy`` = matched rows whose ``resolvedCapNumber`` is the labeled cap or one of the
  ``capNumberCandidates`` / matched rows whose label has any cap.
* ``candidate_cap_top1`` / ``candidate_cap_top_k`` score what a reviewer sees on the same
  denominator: the resolved cap, else the ranked ``candidateLineupIds``. A candidate is in the
  top k only when at most k candidates score at least as high as it, so a tie across the
  cut-off (e.g. the whole roster at one fallback score) never counts as a hit.
* ``backtracked_causes``: precision over rows flagged ``GOAL_CAUSE_BACKTRACKED`` (matched to a
  label of the same definition), recall over labeled ``isLeadToGoal=true`` events recovered by
  such a row.
* ``review_reasons``: how many draft events carry each review reason.
* ``lead_to_goal``: precision over rows with ``isLeadToGoal=true``, recall over labeled
  ``isLeadToGoal=true`` events, plus a hard count of ``isLeadToGoal=true`` on goal definitions.

Anchor metrics
--------------
Anchors are paired by ``type`` and time; period equality is a separate metric, not a
precondition. ``PeriodStart`` is scored against ``firstBallTouchVideoTimeSec`` and the whistle
offset is reported separately. In ``mapped`` mode anchors are paired through the coach's
``modelVideoTimeSec``; in ``time`` mode by time within the tolerance. Offsets are signed
(draft minus ground truth). Anchor ``evidence`` text is never compared; its provenance tags
(``STOPPAGE_END_INFERRED: ...``) are only listed next to each false anchor.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any
from uuid import UUID

from video_analyzer.eval.schema import (
    EvalDraft,
    EvalDraftAnchor,
    EvalDraftCandidate,
    EvalDraftEvent,
    FullMatchGroundTruth,
    GroundTruthAnchor,
    GroundTruthEvent,
    GroundTruthPeriod,
)
from video_analyzer.eval.scoring import (
    DEFAULT_TOLERANCE_SEC,
    match_by_time,
    match_by_time_in_passes,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.verifier.models import GOAL_CAUSE_BACKTRACKED_REASON

GOAL_SCORED_DEFINITION_ID = UUID("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57")
GOAL_CONCEDED_DEFINITION_ID = UUID("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f72")
GOAL_DEFINITION_IDS: frozenset[UUID] = frozenset(
    {GOAL_SCORED_DEFINITION_ID, GOAL_CONCEDED_DEFINITION_ID}
)
ANCHOR_PRECISE_WITHIN_SEC: float = 0.5
"""An anchor counts as precise when its signed offset is within this many seconds."""
MAPPED_ANCHOR_EPSILON_SEC: float = 0.05
"""Max difference between a draft anchor time and the coach's ``modelVideoTimeSec``."""
CANDIDATE_TOP_K: int = 3
"""Rank cut-off of the candidate top-k cap metric."""
_FLOAT_SLACK: float = 1e-9
UNKNOWN_PERIOD_KEY = "unknown"
_PROVENANCE_TAG = re.compile(r"\b([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+):")
"""A pipeline provenance tag in anchor evidence, e.g. ``STOPPAGE_END_INFERRED:``."""


class MatchMode(StrEnum):
    """How draft events and anchors are paired with ground truth."""

    MAPPED = "mapped"
    TIME = "time"


@dataclass(frozen=True, slots=True)
class Ratio:
    """A count ratio; ``value`` is ``None`` when the denominator is zero."""

    numerator: int
    denominator: int
    value: float | None

    @classmethod
    def of(cls, numerator: int, denominator: int) -> Ratio:
        value = round(numerator / denominator, 4) if denominator > 0 else None
        return cls(numerator=numerator, denominator=denominator, value=value)

    def render(self) -> str:
        """Render as ``35.4% (23/65)`` or ``n/a (0/0)``."""
        if self.value is None:
            return f"n/a ({self.numerator}/{self.denominator})"
        return f"{self.value:.1%} ({self.numerator}/{self.denominator})"


@dataclass(frozen=True, slots=True)
class OffsetStats:
    """Signed offsets (draft minus ground truth) of one group of paired anchors."""

    count: int
    mean_offset_sec: float | None
    max_offset_sec: float | None
    """The signed offset with the largest magnitude."""

    @classmethod
    def of(cls, offsets: Sequence[float]) -> OffsetStats:
        if not offsets:
            return cls(count=0, mean_offset_sec=None, max_offset_sec=None)
        return cls(
            count=len(offsets),
            mean_offset_sec=round(sum(offsets) / len(offsets), 3),
            max_offset_sec=round(max(offsets, key=abs), 3),
        )


@dataclass(frozen=True, slots=True)
class EventTypeMetrics:
    """Exact-type precision and recall of one event definition."""

    event_definition_id: str
    short_name: str | None
    """Ground-truth ``shortName`` of the definition, e.g. ``GC`` (``None`` when unlabeled)."""
    name: str | None
    """Draft ``eventName`` of the definition, e.g. ``Goal`` (``None`` when never predicted)."""
    predicted: int
    labeled: int
    exact: int
    precision: Ratio
    """Exact rows of this type / draft rows predicted as this type."""
    recall: Ratio
    """Exact rows of this type / ground-truth events of this type."""

    @property
    def display_name(self) -> str:
        """``GC (Goal)``, ``GC``, ``Goal`` or the definition id, whichever names are known."""
        if self.short_name and self.name:
            return f"{self.short_name} ({self.name})"
        return self.short_name or self.name or self.event_definition_id


@dataclass(frozen=True, slots=True)
class EventMetrics:
    """Event-level type, recall, precision and period metrics."""

    predicted_events: int
    labeled_events: int
    matched_events: int
    exact_row_level: Ratio
    exact_strict: Ratio
    exact_recall: Ratio
    real_event_precision: Ratio
    any_label_recall: Ratio
    exact_by_period: dict[str, Ratio]
    period_label: Ratio
    by_type: tuple[EventTypeMetrics, ...] = ()
    """Per-definition exact-type precision and recall (see the module docstring for the order)."""


@dataclass(frozen=True, slots=True)
class LeadToGoalMetrics:
    """``isLeadToGoal`` precision, recall and goal-definition violations."""

    precision: Ratio
    recall: Ratio
    set_on_goal_definitions: int


@dataclass(frozen=True, slots=True)
class BacktrackedCauseMetrics:
    """Precision and recall of the causes created or confirmed by goal back-tracking."""

    flagged_events: int
    precision: Ratio
    recall: Ratio


@dataclass(frozen=True, slots=True)
class AnchorDetail:
    """One unpaired anchor: a false draft anchor or a missed ground-truth anchor."""

    video_time_sec: float
    type: str
    period_number: int | None
    provenance: tuple[str, ...] = ()
    """Pipeline tags found in a draft anchor's evidence (always empty for missed anchors)."""


@dataclass(frozen=True, slots=True)
class AnchorMetrics:
    """Timeline anchor pairing, precision and signed offset metrics."""

    labeled_anchors: int
    predicted_anchors: int
    matched_anchors: int
    missed_anchors: int
    false_anchors: int
    within_precise: Ratio
    period_label: Ratio
    offsets_by_type: dict[str, OffsetStats]
    period_start_whistle_offset: OffsetStats
    false_anchor_details: tuple[AnchorDetail, ...] = ()
    missed_anchor_details: tuple[AnchorDetail, ...] = ()


@dataclass(frozen=True, slots=True)
class FullMatchReport:
    """All full-match metrics for one draft/ground-truth pair in one match mode."""

    match_mode: str
    tolerance_sec: float
    mapping_rows_resolved: int
    mapping_rows_total: int
    events: EventMetrics
    auto_confirm_precision: Ratio
    cap_accuracy: Ratio
    candidate_cap_top1: Ratio
    candidate_cap_top_k: Ratio
    lead_to_goal: LeadToGoalMetrics
    backtracked_causes: BacktrackedCauseMetrics
    anchors: AnchorMetrics
    review_reasons: dict[str, int]
    """Draft events per review reason, most frequent first."""

    def to_dict(self) -> dict[str, Any]:
        """Return the report as a JSON-serializable dictionary."""
        return asdict(self)


@dataclass(frozen=True, slots=True)
class EventPairing:
    """Draft-to-ground-truth event pairing plus ground-truth periods for unmatched rows."""

    pairs: dict[int, int]
    """Draft event index -> ground-truth event index."""
    unmatched_row_periods: dict[int, int]
    """Draft event index -> period from the mapping, for rows marked false positive."""
    mapping_rows_resolved: int = 0


# --------------------------------------------------------------------------------------------
# Pairing
# --------------------------------------------------------------------------------------------


def mapped_rows_resolved(draft: EvalDraft, truth: FullMatchGroundTruth) -> int:
    """Return how many comparison rows reference a draft event id present in ``draft``."""
    draft_ids = {event.id for event in draft.events if event.id is not None}
    return sum(1 for row in truth.v3_model_comparisons if row.draft_event_id in draft_ids)


def pair_events_mapped(draft: EvalDraft, truth: FullMatchGroundTruth) -> EventPairing:
    """Pair events through the coach's ``draftEventId`` mapping (one-to-one)."""
    index_by_id = {event.id: idx for idx, event in enumerate(draft.events) if event.id}
    pairs: dict[int, int] = {}
    row_periods: dict[int, int] = {}
    seen: set[int] = set()
    resolved = 0
    for comparison in truth.v3_model_comparisons:
        draft_idx = index_by_id.get(comparison.draft_event_id)
        if draft_idx is None or draft_idx in seen:
            continue
        seen.add(draft_idx)
        resolved += 1
        truth_idx = truth.linked_event_index(comparison)
        if truth_idx is not None and truth_idx not in pairs.values():
            pairs[draft_idx] = truth_idx
        elif comparison.ground_truth.period_number is not None:
            row_periods[draft_idx] = comparison.ground_truth.period_number
    return EventPairing(
        pairs=pairs, unmatched_row_periods=row_periods, mapping_rows_resolved=resolved
    )


def pair_events_by_time(
    draft: EvalDraft, truth: FullMatchGroundTruth, tolerance_sec: float
) -> EventPairing:
    """Pair events one-to-one by time within the tolerance, same event type first.

    Pass 1 pairs only draft and ground-truth events with the same ``eventDefinitionId``; pass 2
    pairs the events left over by time alone. Both passes are greedy, closest ``abs(dt)`` first,
    with ties broken by draft index then ground-truth index.

    Migration note (#234): before this change ``time`` mode was a single pure-time pass, so a
    closer wrong-type neighbour could steal an exact-type match; exact-type metrics of earlier
    ``time`` reports are not directly comparable.
    """
    labels = truth.ground_truth_events

    def same_type(draft_idx: int, truth_idx: int) -> bool:
        return _is_exact(draft.events[draft_idx], labels[truth_idx])

    pairs = match_by_time_in_passes(
        [event.video_time_sec for event in draft.events],
        [label.video_time_sec for label in labels],
        tolerance_sec,
        passes=(same_type, None),
    )
    return EventPairing(pairs=dict(pairs), unmatched_row_periods={})


def pair_anchors_mapped(
    predicted: Sequence[EvalDraftAnchor], labeled: Sequence[GroundTruthAnchor]
) -> list[tuple[int, int]]:
    """Pair anchors through the coach's ``modelVideoTimeSec`` (same type, closest unused)."""
    used: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for label_idx, anchor in enumerate(labeled):
        if anchor.model_video_time_sec is None:
            continue
        pred_idx = _closest_anchor(predicted, anchor, anchor.model_video_time_sec, used)
        if pred_idx is not None:
            used.add(pred_idx)
            pairs.append((pred_idx, label_idx))
    return sorted(pairs)


def _closest_anchor(
    predicted: Sequence[EvalDraftAnchor],
    anchor: GroundTruthAnchor,
    target_sec: float,
    used: set[int],
) -> int | None:
    candidates = [
        (abs(pred.video_time_sec - target_sec), idx)
        for idx, pred in enumerate(predicted)
        if idx not in used
        and pred.type == anchor.type
        and _within(pred.video_time_sec - target_sec, MAPPED_ANCHOR_EPSILON_SEC)
    ]
    return min(candidates)[1] if candidates else None


def pair_anchors_by_time(
    predicted: Sequence[EvalDraftAnchor],
    labeled: Sequence[GroundTruthAnchor],
    tolerance_sec: float,
) -> list[tuple[int, int]]:
    """Pair anchors by type and scored time within the tolerance (period is not required)."""
    return match_by_time(
        [anchor.video_time_sec for anchor in predicted],
        [anchor.scored_time_sec for anchor in labeled],
        tolerance_sec,
        is_compatible=lambda p_idx, l_idx: predicted[p_idx].type == labeled[l_idx].type,
    )


def period_at(periods: Sequence[GroundTruthPeriod], time_sec: float) -> int | None:
    """Return the labeled period whose whistle precedes ``time_sec`` (the first one if none)."""
    ordered = sorted(periods, key=lambda period: period.whistle_start_sec)
    if not ordered:
        return None
    started = [period for period in ordered if period.whistle_start_sec <= time_sec]
    return (started[-1] if started else ordered[0]).period_number


# --------------------------------------------------------------------------------------------
# Event metrics
# --------------------------------------------------------------------------------------------


def _is_exact(event: EvalDraftEvent, label: GroundTruthEvent) -> bool:
    return event.event_definition_id == label.event_definition_id


def _within(delta_sec: float, limit_sec: float) -> bool:
    return abs(delta_sec) <= limit_sec + _FLOAT_SLACK


def _row_period(
    draft_idx: int, draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing
) -> int | None:
    truth_idx = pairing.pairs.get(draft_idx)
    if truth_idx is not None:
        return truth.ground_truth_events[truth_idx].period_number
    if draft_idx in pairing.unmatched_row_periods:
        return pairing.unmatched_row_periods[draft_idx]
    return period_at(truth.periods, draft.events[draft_idx].video_time_sec)


def _exact_rows(draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing) -> set[int]:
    return {
        draft_idx
        for draft_idx, truth_idx in pairing.pairs.items()
        if _is_exact(draft.events[draft_idx], truth.ground_truth_events[truth_idx])
    }


def _strict_rows(
    exact: Iterable[int],
    draft: EvalDraft,
    truth: FullMatchGroundTruth,
    pairing: EventPairing,
    tolerance_sec: float,
) -> int:
    return sum(
        1
        for draft_idx in exact
        if _within(
            draft.events[draft_idx].video_time_sec
            - truth.ground_truth_events[pairing.pairs[draft_idx]].video_time_sec,
            tolerance_sec,
        )
    )


def _period_key(period: int | None) -> str:
    return UNKNOWN_PERIOD_KEY if period is None else str(period)


def _exact_by_period(row_periods: Sequence[int | None], exact: set[int]) -> dict[str, Ratio]:
    rows: dict[str, int] = defaultdict(int)
    hits: dict[str, int] = defaultdict(int)
    for draft_idx, period in enumerate(row_periods):
        key = _period_key(period)
        rows[key] += 1
        hits[key] += int(draft_idx in exact)
    ordered = sorted(rows, key=lambda key: (key == UNKNOWN_PERIOD_KEY, key.zfill(4)))
    return {key: Ratio.of(hits[key], rows[key]) for key in ordered}


def _first_names(named: Iterable[tuple[UUID, str | None]]) -> dict[UUID, str]:
    """Map each definition id to its first non-empty name."""
    names: dict[UUID, str] = {}
    for definition_id, name in named:
        if name:
            names.setdefault(definition_id, name)
    return names


def _type_sort_key(metrics: EventTypeMetrics) -> tuple[int, int, str, str]:
    return (
        -metrics.labeled,
        -metrics.predicted,
        metrics.display_name.casefold(),
        metrics.event_definition_id,
    )


def score_event_types(
    draft: EvalDraft, truth: FullMatchGroundTruth, exact: Iterable[int]
) -> tuple[EventTypeMetrics, ...]:
    """Exact-type precision and recall per event definition, most labeled first.

    Args:
        draft: The scored draft.
        truth: The ground truth it is scored against.
        exact: Draft event indices paired with a ground-truth event of the same definition.

    Returns:
        One entry per definition that is predicted or labeled at least once.
    """
    labels = truth.ground_truth_events
    predicted = Counter(event.event_definition_id for event in draft.events)
    labeled = Counter(label.event_definition_id for label in labels)
    hits = Counter(draft.events[draft_idx].event_definition_id for draft_idx in exact)
    short_names = _first_names((label.event_definition_id, label.short_name) for label in labels)
    names = _first_names((event.event_definition_id, event.event_name) for event in draft.events)
    metrics = (
        EventTypeMetrics(
            event_definition_id=str(definition_id),
            short_name=short_names.get(definition_id),
            name=names.get(definition_id),
            predicted=predicted[definition_id],
            labeled=labeled[definition_id],
            exact=hits[definition_id],
            precision=Ratio.of(hits[definition_id], predicted[definition_id]),
            recall=Ratio.of(hits[definition_id], labeled[definition_id]),
        )
        for definition_id in predicted.keys() | labeled.keys()
    )
    return tuple(sorted(metrics, key=_type_sort_key))


def score_events(
    draft: EvalDraft,
    truth: FullMatchGroundTruth,
    pairing: EventPairing,
    tolerance_sec: float,
) -> EventMetrics:
    """Compute event type, recall, precision and period metrics for one pairing."""
    predicted = len(draft.events)
    labeled = len(truth.ground_truth_events)
    matched = len(pairing.pairs)
    exact = _exact_rows(draft, truth, pairing)
    row_periods = [_row_period(idx, draft, truth, pairing) for idx in range(predicted)]
    period_correct = sum(
        1
        for event, period in zip(draft.events, row_periods, strict=True)
        if period is not None and event.period_number == period
    )
    return EventMetrics(
        predicted_events=predicted,
        labeled_events=labeled,
        matched_events=matched,
        exact_row_level=Ratio.of(len(exact), predicted),
        exact_strict=Ratio.of(_strict_rows(exact, draft, truth, pairing, tolerance_sec), predicted),
        exact_recall=Ratio.of(len(exact), labeled),
        real_event_precision=Ratio.of(matched, predicted),
        any_label_recall=Ratio.of(matched, labeled),
        exact_by_period=_exact_by_period(row_periods, exact),
        period_label=Ratio.of(period_correct, predicted),
        by_type=score_event_types(draft, truth, exact),
    )


def _cap_accepted(event: EvalDraftEvent, label: GroundTruthEvent) -> bool:
    accepted = label.accepted_cap_numbers
    return not accepted or event.resolved_cap_number in accepted


def score_auto_confirm(
    draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing
) -> Ratio:
    """Precision over every auto-confirmed draft event; unmatched ones count as wrong."""
    confirmed = [idx for idx, event in enumerate(draft.events) if event.needs_review is False]
    correct = 0
    for draft_idx in confirmed:
        truth_idx = pairing.pairs.get(draft_idx)
        if truth_idx is None:
            continue
        event, label = draft.events[draft_idx], truth.ground_truth_events[truth_idx]
        correct += int(_is_exact(event, label) and _cap_accepted(event, label))
    return Ratio.of(correct, len(confirmed))


def score_caps(draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing) -> Ratio:
    """Cap accuracy over matched rows whose label has a cap or cap candidates."""
    capped = [
        (draft.events[d_idx], truth.ground_truth_events[t_idx])
        for d_idx, t_idx in pairing.pairs.items()
        if truth.ground_truth_events[t_idx].accepted_cap_numbers
    ]
    correct = sum(1 for event, label in capped if _cap_accepted(event, label))
    return Ratio.of(correct, len(capped))


def top_candidate_caps(candidates: Sequence[EvalDraftCandidate] | None, k: int) -> frozenset[int]:
    """Caps of the candidates that are in the top ``k`` whatever the tie-breaking.

    A candidate qualifies when at most ``k`` candidates (itself included) score at least as
    high, so a tie that straddles the cut-off never counts. A missing score ranks as 0.
    """
    ranked = [candidate for candidate in candidates or () if candidate.cap_number is not None]
    scores = [candidate.score or 0.0 for candidate in ranked]
    return frozenset(
        candidate.cap_number
        for candidate, score in zip(ranked, scores, strict=True)
        if candidate.cap_number is not None
        and sum(1 for other in scores if other >= score - _FLOAT_SLACK) <= k
    )


def reviewer_caps(event: EvalDraftEvent, k: int) -> frozenset[int]:
    """At most ``k`` caps a reviewer sees first for ``event``.

    The resolved cap, when present, takes the first slot; the remaining ``k - 1`` slots go to
    the unambiguous top other candidates. Without a resolved cap all ``k`` slots are candidates.
    """
    resolved = event.resolved_cap_number
    if resolved is None:
        return top_candidate_caps(event.candidate_lineup_ids, k)
    others = [c for c in event.candidate_lineup_ids or () if c.cap_number != resolved]
    return frozenset({resolved}) | top_candidate_caps(others, k - 1)


def score_candidate_caps(
    draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing, k: int
) -> Ratio:
    """Matched rows whose labeled cap is among the reviewer's top-``k`` caps (cap denominator)."""
    capped = [
        (draft.events[d_idx], truth.ground_truth_events[t_idx].accepted_cap_numbers)
        for d_idx, t_idx in pairing.pairs.items()
        if truth.ground_truth_events[t_idx].accepted_cap_numbers
    ]
    correct = sum(1 for event, accepted in capped if reviewer_caps(event, k) & accepted)
    return Ratio.of(correct, len(capped))


def _is_backtracked(event: EvalDraftEvent) -> bool:
    return GOAL_CAUSE_BACKTRACKED_REASON in (event.review_reasons or ())


def score_backtracked_causes(
    draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing
) -> BacktrackedCauseMetrics:
    """Precision of back-tracked rows and their recall of labeled ``isLeadToGoal`` causes."""
    labels = truth.ground_truth_events
    exact_backtracked = {
        d_idx: t_idx
        for d_idx, t_idx in pairing.pairs.items()
        if _is_backtracked(draft.events[d_idx]) and _is_exact(draft.events[d_idx], labels[t_idx])
    }
    flagged = sum(1 for event in draft.events if _is_backtracked(event))
    lead_to_goal = sum(1 for label in labels if label.is_lead_to_goal)
    recalled = sum(1 for t_idx in exact_backtracked.values() if labels[t_idx].is_lead_to_goal)
    return BacktrackedCauseMetrics(
        flagged_events=flagged,
        precision=Ratio.of(len(exact_backtracked), flagged),
        recall=Ratio.of(recalled, lead_to_goal),
    )


def count_review_reasons(draft: EvalDraft) -> dict[str, int]:
    """Draft events per review reason, most frequent first (ties by name)."""
    counts = Counter(
        reason for event in draft.events for reason in dict.fromkeys(event.review_reasons or ())
    )
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def score_lead_to_goal(
    draft: EvalDraft, truth: FullMatchGroundTruth, pairing: EventPairing
) -> LeadToGoalMetrics:
    """``isLeadToGoal`` precision/recall and the count set on goal definitions."""
    flagged = [idx for idx, event in enumerate(draft.events) if event.is_lead_to_goal]
    correct = sum(
        1
        for idx in flagged
        if idx in pairing.pairs and truth.ground_truth_events[pairing.pairs[idx]].is_lead_to_goal
    )
    draft_by_truth = {t_idx: d_idx for d_idx, t_idx in pairing.pairs.items()}
    labeled = [idx for idx, label in enumerate(truth.ground_truth_events) if label.is_lead_to_goal]
    recalled = sum(
        1
        for idx in labeled
        if idx in draft_by_truth and draft.events[draft_by_truth[idx]].is_lead_to_goal
    )
    on_goals = sum(
        1 for idx in flagged if draft.events[idx].event_definition_id in GOAL_DEFINITION_IDS
    )
    return LeadToGoalMetrics(
        precision=Ratio.of(correct, len(flagged)),
        recall=Ratio.of(recalled, len(labeled)),
        set_on_goal_definitions=on_goals,
    )


# --------------------------------------------------------------------------------------------
# Anchor metrics
# --------------------------------------------------------------------------------------------


def _offsets_by_type(
    pairs: Sequence[tuple[int, int]],
    predicted: Sequence[EvalDraftAnchor],
    labeled: Sequence[GroundTruthAnchor],
) -> dict[str, OffsetStats]:
    grouped: dict[str, list[float]] = {str(anchor_type): [] for anchor_type in TimeAnchorType}
    for pred_idx, label_idx in pairs:
        label = labeled[label_idx]
        grouped[str(label.type)].append(predicted[pred_idx].video_time_sec - label.scored_time_sec)
    return {anchor_type: OffsetStats.of(values) for anchor_type, values in grouped.items()}


def _whistle_offsets(
    pairs: Sequence[tuple[int, int]],
    predicted: Sequence[EvalDraftAnchor],
    labeled: Sequence[GroundTruthAnchor],
) -> OffsetStats:
    offsets = [
        predicted[pred_idx].video_time_sec - labeled[label_idx].whistle_video_time_sec
        for pred_idx, label_idx in pairs
        if labeled[label_idx].type == TimeAnchorType.PERIOD_START
        and labeled[label_idx].whistle_video_time_sec is not None
    ]
    return OffsetStats.of(offsets)


def provenance_tags(evidence: str | None) -> tuple[str, ...]:
    """Pipeline tags (``STOPPAGE_END_INFERRED: ...``) in a draft anchor's evidence, in order."""
    return tuple(dict.fromkeys(_PROVENANCE_TAG.findall(evidence or "")))


def _unpaired_details(
    pairs: Sequence[tuple[int, int]],
    predicted: Sequence[EvalDraftAnchor],
    labeled: Sequence[GroundTruthAnchor],
) -> tuple[tuple[AnchorDetail, ...], tuple[AnchorDetail, ...]]:
    """Return the false draft anchors and the missed ground-truth anchors, in time order."""
    paired_predicted = {pred_idx for pred_idx, _ in pairs}
    paired_labeled = {label_idx for _, label_idx in pairs}
    false = (
        AnchorDetail(
            video_time_sec=anchor.video_time_sec,
            type=anchor.type,
            period_number=anchor.period_number,
            provenance=provenance_tags(anchor.evidence),
        )
        for idx, anchor in enumerate(predicted)
        if idx not in paired_predicted
    )
    missed = (
        AnchorDetail(
            video_time_sec=anchor.scored_time_sec,
            type=str(anchor.type),
            period_number=anchor.period_number,
        )
        for idx, anchor in enumerate(labeled)
        if idx not in paired_labeled
    )
    return (
        tuple(sorted(false, key=lambda detail: detail.video_time_sec)),
        tuple(sorted(missed, key=lambda detail: detail.video_time_sec)),
    )


def score_anchors(
    draft: EvalDraft,
    truth: FullMatchGroundTruth,
    match_mode: MatchMode,
    tolerance_sec: float,
) -> AnchorMetrics:
    """Pair anchors by type and time and compute precision, period and offset metrics."""
    predicted = draft.time_anchors
    labeled = truth.ground_truth_time_anchors
    if match_mode == MatchMode.MAPPED:
        pairs = pair_anchors_mapped(predicted, labeled)
    else:
        pairs = pair_anchors_by_time(predicted, labeled, tolerance_sec)
    precise = sum(
        1
        for pred_idx, label_idx in pairs
        if _within(
            predicted[pred_idx].video_time_sec - labeled[label_idx].scored_time_sec,
            ANCHOR_PRECISE_WITHIN_SEC,
        )
    )
    period_correct = sum(
        1
        for pred_idx, label_idx in pairs
        if labeled[label_idx].period_number is not None
        and predicted[pred_idx].period_number == labeled[label_idx].period_number
    )
    false_details, missed_details = _unpaired_details(pairs, predicted, labeled)
    return AnchorMetrics(
        labeled_anchors=len(labeled),
        predicted_anchors=len(predicted),
        matched_anchors=len(pairs),
        missed_anchors=len(labeled) - len(pairs),
        false_anchors=len(predicted) - len(pairs),
        within_precise=Ratio.of(precise, len(labeled)),
        period_label=Ratio.of(period_correct, len(pairs)),
        offsets_by_type=_offsets_by_type(pairs, predicted, labeled),
        period_start_whistle_offset=_whistle_offsets(pairs, predicted, labeled),
        false_anchor_details=false_details,
        missed_anchor_details=missed_details,
    )


# --------------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------------


def available_match_modes(draft: EvalDraft, truth: FullMatchGroundTruth) -> list[MatchMode]:
    """Return ``[mapped, time]`` when the mapping resolves against the draft, else ``[time]``."""
    if mapped_rows_resolved(draft, truth) > 0:
        return [MatchMode.MAPPED, MatchMode.TIME]
    return [MatchMode.TIME]


def evaluate_full_match(
    draft: EvalDraft,
    truth: FullMatchGroundTruth,
    tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
    match_mode: MatchMode = MatchMode.MAPPED,
) -> FullMatchReport:
    """Score a draft against full-match ground truth in one match mode.

    Args:
        draft: Lenient view of the draft JSON produced by ``tta-video-analyzer analyze``.
        truth: Coach-verified full-match ground truth.
        tolerance_sec: Time tolerance for time matching and for the strict exact-type metric.
        match_mode: ``mapped`` (coach mapping) or ``time`` (greedy by time, same type first).

    Returns:
        The full metric report for the requested mode.

    Raises:
        ValueError: If ``tolerance_sec`` is not finite or is negative, or if ``mapped`` mode is
            requested but no ``draftEventId`` of the mapping exists in the draft.
    """
    if not math.isfinite(tolerance_sec) or tolerance_sec < 0:
        raise ValueError("tolerance_sec must be a finite, non-negative number.")
    if match_mode == MatchMode.MAPPED:
        pairing = pair_events_mapped(draft, truth)
        if pairing.mapping_rows_resolved == 0:
            raise ValueError(
                "mapped mode needs v3ModelComparisons draftEventId values that exist in the draft."
            )
    else:
        pairing = pair_events_by_time(draft, truth, tolerance_sec)
    return FullMatchReport(
        match_mode=str(match_mode),
        tolerance_sec=tolerance_sec,
        mapping_rows_resolved=mapped_rows_resolved(draft, truth),
        mapping_rows_total=len(truth.v3_model_comparisons),
        events=score_events(draft, truth, pairing, tolerance_sec),
        auto_confirm_precision=score_auto_confirm(draft, truth, pairing),
        cap_accuracy=score_caps(draft, truth, pairing),
        candidate_cap_top1=score_candidate_caps(draft, truth, pairing, 1),
        candidate_cap_top_k=score_candidate_caps(draft, truth, pairing, CANDIDATE_TOP_K),
        lead_to_goal=score_lead_to_goal(draft, truth, pairing),
        backtracked_causes=score_backtracked_causes(draft, truth, pairing),
        anchors=score_anchors(draft, truth, match_mode, tolerance_sec),
        review_reasons=count_review_reasons(draft),
    )


def _format_offset(stats: OffsetStats) -> str:
    if stats.count == 0:
        return "n/a (0 paired)"
    return (
        f"mean {stats.mean_offset_sec:+.2f}s, max {stats.max_offset_sec:+.2f}s "
        f"({stats.count} paired)"
    )


def _event_lines(events: EventMetrics) -> list[str]:
    by_period = ", ".join(
        f"{'Q' + key if key != UNKNOWN_PERIOD_KEY else key} {ratio.numerator}/{ratio.denominator}"
        for key, ratio in events.exact_by_period.items()
    )
    return [
        f"  Events: {events.predicted_events} predicted, {events.labeled_events} labeled, "
        f"{events.matched_events} matched",
        f"  Exact type (row level):     {events.exact_row_level.render()}",
        f"  Exact type (strict):        {events.exact_strict.render()}",
        f"  Exact recall:               {events.exact_recall.render()}",
        f"  Real-event precision:       {events.real_event_precision.render()}",
        f"  Any-label recall:           {events.any_label_recall.render()}",
        f"  Exact type by GT period:    {by_period or 'n/a'}",
        f"  Period label correct:       {events.period_label.render()}",
        *_event_type_lines(events.by_type),
    ]


def _event_type_lines(by_type: Sequence[EventTypeMetrics]) -> list[str]:
    """Per-type table: predicted and labeled counts, exact-type precision and recall."""
    if not by_type:
        return [f"  {'Exact type by event type:':<28}none"]
    width = max(len(metrics.display_name) for metrics in by_type) + 1
    rows = [
        f"    {metrics.display_name:<{width}}{metrics.predicted:>4} pred {metrics.labeled:>4} GT"
        f"   precision {metrics.precision.render():<16} recall {metrics.recall.render()}"
        for metrics in by_type
    ]
    return ["  Exact type by event type:", *rows]


def _anchor_lines(anchors: AnchorMetrics) -> list[str]:
    precise_label = f"Anchors within {ANCHOR_PRECISE_WITHIN_SEC:g}s:"
    lines = [
        f"  Anchors: {anchors.predicted_anchors} predicted, {anchors.labeled_anchors} labeled, "
        f"{anchors.matched_anchors} paired, {anchors.missed_anchors} missed, "
        f"{anchors.false_anchors} false",
        f"  {precise_label:<28}{anchors.within_precise.render()}",
        f"  Anchor period correct:      {anchors.period_label.render()}",
    ]
    lines += [
        f"    {anchor_type + ' offset:':<26}{_format_offset(stats)}"
        for anchor_type, stats in anchors.offsets_by_type.items()
    ]
    lines.append(
        f"    {'PeriodStart vs whistle:':<26}{_format_offset(anchors.period_start_whistle_offset)}"
    )
    lines += _detail_lines("False anchors:", anchors.false_anchor_details)
    lines += _detail_lines("Missed anchors:", anchors.missed_anchor_details)
    return lines


def _format_detail(detail: AnchorDetail) -> str:
    period = f"Q{detail.period_number}" if detail.period_number is not None else "Q?"
    text = f"    {period} {detail.type} {detail.video_time_sec:.1f}s"
    if detail.provenance:
        text += f" [{', '.join(detail.provenance)}]"
    return text


def _detail_lines(title: str, details: Sequence[AnchorDetail]) -> list[str]:
    if not details:
        return [f"  {title:<28}none"]
    return [f"  {title}", *(_format_detail(detail) for detail in details)]


def _review_reason_lines(review_reasons: dict[str, int]) -> list[str]:
    if not review_reasons:
        return [f"  {'Review reasons:':<28}none"]
    return ["  Review reasons:"] + [
        f"    {reason + ':':<34}{count}" for reason, count in review_reasons.items()
    ]


def format_full_match_report(report: FullMatchReport, label_id: str | None = None) -> str:
    """Render one mode's report as a human-readable block for the CLI."""
    header = f"Full-match evaluation [{report.match_mode}] (tolerance +/-{report.tolerance_sec:g}s)"
    if label_id:
        header += f" for '{label_id}'"
    ltg = report.lead_to_goal
    backtracked = report.backtracked_causes
    top_k_label = f"Candidate cap top-{CANDIDATE_TOP_K}:"
    lines = [
        header,
        f"  Mapping rows resolved:      {report.mapping_rows_resolved}/{report.mapping_rows_total}",
        *_event_lines(report.events),
        f"  Auto-confirm precision:     {report.auto_confirm_precision.render()}",
        f"  Cap accuracy:               {report.cap_accuracy.render()}",
        f"  Candidate cap top-1:        {report.candidate_cap_top1.render()}",
        f"  {top_k_label:<28}{report.candidate_cap_top_k.render()}",
        f"  isLeadToGoal precision:     {ltg.precision.render()}",
        f"  isLeadToGoal recall:        {ltg.recall.render()}",
        f"  isLeadToGoal on goals:      {ltg.set_on_goal_definitions}",
        f"  Back-tracked causes:        {backtracked.flagged_events} flagged",
        f"    {'precision:':<26}{backtracked.precision.render()}",
        f"    {'recall (isLeadToGoal):':<26}{backtracked.recall.render()}",
        *_anchor_lines(report.anchors),
        *_review_reason_lines(report.review_reasons),
    ]
    return "\n".join(lines)
