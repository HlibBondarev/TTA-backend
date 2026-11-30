"""Chronological period segmentation of time anchors and events after verification.

Gemini labels periods per chunk, without absolute time or the context of earlier chunks, so the
raw ``period_number`` of an anchor or event is unreliable (a full match can come back labelled
period 1 throughout). This module rebuilds the periods from the surviving ``PeriodStart`` and
``PeriodEnd`` anchors in time order and reassigns ``period_number`` on every anchor and event:

* Boundaries are grouped chronologically. Same-type boundaries closer than half a nominal period
  are duplicates; farther apart they mean the opposite boundary in between was missed.
* A missing boundary is inferred from its neighbouring period (bounded by the sport's break
  length) and from the evidence inside the period, and is flagged ``PERIOD_BOUNDARY_INFERRED``.
* Stoppage anchors are discarded only when they fall outside every period. Events outside every
  period are kept on the nearest period and flagged for review instead of being moved silently.
* Stoppages are re-pruned per segmented period, and no emitted period can have zero active play
  time, because the SQL clean-time normalizer raises for such a period.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import pairwise

from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.stoppage_pruning import (
    prune_orphan_stoppage_ends,
    prune_superseded_stoppage_starts,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import SportConfigurationSnapshot
from video_analyzer.sport.profile import SportProfile

PERIOD_BOUNDARY_INFERRED: str = "PERIOD_BOUNDARY_INFERRED"
OUTSIDE_PERIOD_REASON: str = "OUTSIDE_PERIOD"
PERIOD_ZERO_ACTIVE_TIME_REASON: str = "PERIOD_ZERO_ACTIVE_TIME"

DEFAULT_PERIODS_COUNT: int = 4
DEFAULT_NOMINAL_PERIOD_SEC: float = 480.0
DEFAULT_PERIOD_BREAK_SEC: float = 120.0

# Same-type boundaries closer than this share of a nominal period are duplicates.
_DUPLICATE_WINDOW_RATIO: float = 0.5
# Minimum spacing kept between an inferred boundary and its neighbouring boundary.
_INFERRED_GAP_SEC: float = 0.5
_INFERRED_CONFIDENCE: float = 0.5
# Inferred anchor timestamps are rounded to milliseconds.
_TIME_DECIMALS: int = 3

_BOUNDARY_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END}
)
# Tie order at equal timestamps. The SQL normalizer orders by timestamp only, so ties are
# arbitrary there; putting active-play openers first never overstates active time.
_TIE_RANK: dict[TimeAnchorType, int] = {
    TimeAnchorType.PERIOD_START: 0,
    TimeAnchorType.STOPPAGE_END: 1,
    TimeAnchorType.STOPPAGE_START: 2,
    TimeAnchorType.PERIOD_END: 3,
}
# Segments that open with these anchors count as active play in the SQL normalizer.
_ACTIVE_OPENERS: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.PERIOD_START, TimeAnchorType.STOPPAGE_END}
)


@dataclass(frozen=True, slots=True)
class PeriodRules:
    """Match-level period constraints used to segment and infer boundaries.

    Attributes:
        periods_count: Regular periods of the match (sport configuration).
        nominal_period_sec: Nominal active play time of one period.
        period_start_lead_sec: Seconds before a ``PeriodStart`` that still belong to the period.
        breaks_sec: Nominal break after period ``n`` at index ``n - 1``.
        default_break_sec: Break used for periods beyond ``breaks_sec`` (e.g. overtime).
    """

    periods_count: int = DEFAULT_PERIODS_COUNT
    nominal_period_sec: float = DEFAULT_NOMINAL_PERIOD_SEC
    period_start_lead_sec: float = 0.0
    breaks_sec: tuple[float, ...] = ()
    default_break_sec: float = DEFAULT_PERIOD_BREAK_SEC

    @property
    def duplicate_window_sec(self) -> float:
        """Same-type boundaries closer than this are duplicates of one boundary."""
        return self.nominal_period_sec * _DUPLICATE_WINDOW_RATIO

    def break_after(self, period_number: int) -> float:
        """Nominal break in seconds after ``period_number``."""
        if 1 <= period_number <= len(self.breaks_sec):
            return self.breaks_sec[period_number - 1]
        return self.default_break_sec

    @classmethod
    def for_match(
        cls, configuration: SportConfigurationSnapshot, profile: SportProfile
    ) -> PeriodRules:
        """Build the rules from the match's sport configuration and sport profile."""
        count = configuration.periods_count
        return cls(
            periods_count=count,
            nominal_period_sec=configuration.period_duration_minutes * 60.0,
            period_start_lead_sec=profile.period_start_lead_sec,
            breaks_sec=tuple(
                profile.break_after_period_sec(number, count) for number in range(1, count + 1)
            ),
            default_break_sec=profile.break_after_period_sec(count + 1, count),
        )


# ------------------------------------------------------------------------------------------
# Chronological boundary grouping (shared with the anchor reconciler)
# ------------------------------------------------------------------------------------------


@dataclass(slots=True)
class PeriodSlot:
    """Boundary anchors that describe one period, in time order.

    ``start`` is the earliest and ``end`` the latest boundary of its type; every other member is
    a duplicate observation of one of them. Either side can be missing.
    """

    start: Pass1AnchorCandidate | None = None
    end: Pass1AnchorCandidate | None = None
    members: list[Pass1AnchorCandidate] = field(default_factory=list)

    @property
    def duplicates(self) -> list[Pass1AnchorCandidate]:
        """Members that are neither the selected start nor the selected end."""
        return [m for m in self.members if m is not self.start and m is not self.end]

    def label_hint(self) -> int | None:
        """Most common raw period label of the selected boundaries (lowest on a tie)."""
        return _label_mode(anchor for anchor in (self.start, self.end) if anchor is not None)


def _label_mode(items: Iterable[Pass1AnchorCandidate | Pass1EventCandidate]) -> int | None:
    counts = Counter(item.period_number for item in items)
    if not counts:
        return None
    return min(counts, key=lambda label: (-counts[label], label))


def _boundary_sort_key(anchor: Pass1AnchorCandidate) -> tuple[float, int]:
    # At equal times a PeriodEnd closes the previous period before a PeriodStart opens the next.
    return anchor.video_time_sec, 0 if anchor.type == TimeAnchorType.PERIOD_END else 1


def group_period_boundaries(
    anchors: Iterable[Pass1AnchorCandidate], duplicate_window_sec: float
) -> list[PeriodSlot]:
    """Group ``PeriodStart``/``PeriodEnd`` anchors into chronological periods.

    Raw period labels are ignored. A ``PeriodStart`` after a ``PeriodEnd`` opens the next
    period; two starts (or two ends) at least ``duplicate_window_sec`` apart belong to different
    periods, so the boundary between them is missing and must be inferred.
    """
    boundaries = sorted((a for a in anchors if a.type in _BOUNDARY_TYPES), key=_boundary_sort_key)
    slots: list[PeriodSlot] = []
    for anchor in boundaries:
        if not slots or not _joins(slots[-1], anchor, duplicate_window_sec):
            slots.append(PeriodSlot())
        _attach(slots[-1], anchor)
    return slots


def _joins(slot: PeriodSlot, anchor: Pass1AnchorCandidate, window_sec: float) -> bool:
    if anchor.type == TimeAnchorType.PERIOD_START:
        if slot.end is not None or slot.start is None:
            return False
        return anchor.video_time_sec - slot.start.video_time_sec < window_sec
    if slot.end is None:
        return True
    first_end = min(m.video_time_sec for m in slot.members if m.type == TimeAnchorType.PERIOD_END)
    return anchor.video_time_sec - first_end < window_sec


def _attach(slot: PeriodSlot, anchor: Pass1AnchorCandidate) -> None:
    slot.members.append(anchor)
    if anchor.type == TimeAnchorType.PERIOD_END:
        slot.end = anchor
    elif slot.start is None:
        slot.start = anchor


def slot_index_at(slots: Sequence[PeriodSlot], time_sec: float) -> int:
    """Index of the slot that owns ``time_sec`` (0 before the first slot opens).

    A slot opens at its ``PeriodStart``; a slot without one opens right after the previous
    slot's ``PeriodEnd``. Times in a break therefore belong to the preceding slot.
    """
    index = 0
    for position in range(1, len(slots)):
        if not _opened_by(slots[position], slots[position - 1], time_sec):
            break
        index = position
    return index


def _opened_by(slot: PeriodSlot, previous: PeriodSlot, time_sec: float) -> bool:
    if slot.start is not None:
        return slot.start.video_time_sec <= time_sec
    if previous.end is not None:
        return previous.end.video_time_sec < time_sec
    return False


def number_periods(hints: Sequence[int | None], periods_count: int) -> list[int]:
    """Number chronological periods 1.. in time order.

    Raw label hints only place a partial recording: the first period may start later than 1
    (a clip from period 3), and a gap is left where periods were not observed at all, but
    numbers always increase and never skip so far that later periods exceed ``periods_count``.
    """
    numbers: list[int] = []
    previous = 0
    total = len(hints)
    for position, hint in enumerate(hints):
        lowest = previous + 1
        highest = max(lowest, periods_count - (total - position - 1))
        number = lowest if hint is None else min(max(hint, lowest), highest)
        numbers.append(number)
        previous = number
    return numbers


def provisional_period_numbers(
    anchors: Sequence[Pass1AnchorCandidate], rules: PeriodRules
) -> dict[int, int]:
    """Map ``id(anchor)`` to its chronological period number, ignoring raw labels.

    Used before verification to group anchors for reconciliation: boundaries are grouped by
    :func:`group_period_boundaries`, every other anchor belongs to the slot open at its time.
    Without any boundary all anchors share one period placed by their most common raw label.
    """
    slots = group_period_boundaries(anchors, rules.duplicate_window_sec)
    if not slots:
        hint = _label_mode(anchors)
        number = number_periods([hint], rules.periods_count)[0]
        return {id(anchor): number for anchor in anchors}
    numbers = number_periods([slot.label_hint() for slot in slots], rules.periods_count)
    owners = {
        id(member): numbers[position]
        for position, slot in enumerate(slots)
        for member in slot.members
    }
    return {
        id(anchor): owners.get(id(anchor), numbers[slot_index_at(slots, anchor.video_time_sec)])
        for anchor in anchors
    }


# ------------------------------------------------------------------------------------------
# SQL clean-time replica
# ------------------------------------------------------------------------------------------


def anchor_order_key(anchor: Pass1AnchorCandidate) -> tuple[float, int]:
    """Time order of anchors with a deterministic tie order (active-play openers first)."""
    return anchor.video_time_sec, _TIE_RANK[anchor.type]


def clean_active_seconds(anchors: Iterable[Pass1AnchorCandidate]) -> float:
    """Active play seconds of one period exactly as ``normalize_match_events_time`` sums them.

    The anchors are ordered by time; every gap that opens with a ``PeriodStart`` or a
    ``StoppageEnd`` counts as active play until the next anchor. Equal timestamps use
    :func:`anchor_order_key`, which never overstates active time.
    """
    ordered = sorted(anchors, key=anchor_order_key)
    return sum(
        nxt.video_time_sec - cur.video_time_sec
        for cur, nxt in pairwise(ordered)
        if cur.type in _ACTIVE_OPENERS
    )


# ------------------------------------------------------------------------------------------
# Post-verification segmentation
# ------------------------------------------------------------------------------------------


@dataclass(slots=True)
class SegmentedPeriod:
    """One chronological period with its (observed or inferred) boundaries."""

    period_number: int
    start: Pass1AnchorCandidate
    end: Pass1AnchorCandidate
    start_inferred: bool = False
    end_inferred: bool = False
    active_sec: float = 0.0
    anchored: bool = True

    def contains(self, time_sec: float) -> bool:
        return self.start.video_time_sec <= time_sec <= self.end.video_time_sec

    def distance_to(self, time_sec: float) -> float:
        if time_sec < self.start.video_time_sec:
            return self.start.video_time_sec - time_sec
        return max(0.0, time_sec - self.end.video_time_sec)


@dataclass(frozen=True, slots=True)
class DiscardedAnchor:
    """An anchor removed by segmentation, with the reason."""

    anchor: Pass1AnchorCandidate
    reason: str


@dataclass(frozen=True, slots=True)
class PeriodChange:
    """Period number of one anchor or event before and after segmentation."""

    subject: Pass1AnchorCandidate | Pass1EventCandidate
    previous_period: int | None
    period_number: int


@dataclass(slots=True)
class PeriodSegmentationResult:
    """Segmented anchors and events plus the decisions behind them."""

    anchors: list[Pass1AnchorCandidate]
    events: list[Pass1EventCandidate]
    periods: list[SegmentedPeriod] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    discarded: list[DiscardedAnchor] = field(default_factory=list)
    changes: list[PeriodChange] = field(default_factory=list)

    @property
    def inferred_boundary_count(self) -> int:
        return sum(int(p.start_inferred) + int(p.end_inferred) for p in self.periods)

    @property
    def observed_boundary_count(self) -> int:
        return 2 * len(self.periods) - self.inferred_boundary_count


@dataclass(slots=True)
class _Run:
    """Mutable state of one segmentation run."""

    anchors: list[Pass1AnchorCandidate]
    events: list[Pass1EventCandidate]
    total_duration_sec: float
    warnings: list[str] = field(default_factory=list)
    discarded: list[DiscardedAnchor] = field(default_factory=list)

    def discard(self, anchor: Pass1AnchorCandidate, reason: str) -> None:
        self.discarded.append(DiscardedAnchor(anchor=anchor, reason=reason))

    def remove(self, anchors: Iterable[Pass1AnchorCandidate]) -> None:
        dropped = {id(anchor) for anchor in anchors}
        self.anchors = [a for a in self.anchors if id(a) not in dropped]

    @property
    def stoppages(self) -> list[Pass1AnchorCandidate]:
        return [a for a in self.anchors if a.type not in _BOUNDARY_TYPES]


class PeriodSegmenter:
    """Rebuilds periods chronologically and reassigns ``period_number`` by time."""

    def __init__(self, rules: PeriodRules | None = None) -> None:
        self._rules = rules or PeriodRules()

    def segment(
        self,
        anchors: Sequence[Pass1AnchorCandidate],
        events: Sequence[Pass1EventCandidate],
        total_duration_sec: float,
    ) -> PeriodSegmentationResult:
        """Segment verified ``anchors`` and ``events`` into chronological periods.

        Args:
            anchors: Anchors that survived verification (raw period labels are ignored).
            events: Event candidates that survived verification.
            total_duration_sec: Video duration, the outer bound of an inferred boundary.

        Returns:
            The segmented anchors (sorted by period and time), the same event objects with
            reassigned periods (input order kept), the periods and every decision.
        """
        previous = {id(item): item.period_number for item in [*anchors, *events]}
        run = _Run(
            anchors=list(anchors), events=list(events), total_duration_sec=total_duration_sec
        )
        slots = self._slots(run)
        if not slots:
            return PeriodSegmentationResult(anchors=run.anchors, events=run.events)
        periods = self._build_periods(run, slots)
        self._assign_stoppages(run, periods)
        self._assign_events(run, periods)
        self._finalize_anchors(run, periods)
        self._enforce_active_time(run, periods)
        self._check_period_count(run, periods)
        run.anchors.sort(key=lambda a: (a.period_number, *anchor_order_key(a)))
        return PeriodSegmentationResult(
            anchors=run.anchors,
            events=run.events,
            periods=periods,
            warnings=run.warnings,
            discarded=run.discarded,
            changes=[
                PeriodChange(item, previous.get(id(item)), item.period_number)
                for item in [*run.anchors, *run.events]
            ],
        )

    # -------------------------------------------------------------------- slots

    def _slots(self, run: _Run) -> list[PeriodSlot]:
        slots = group_period_boundaries(run.anchors, self._rules.duplicate_window_sec)
        duplicates = [duplicate for slot in slots for duplicate in slot.duplicates]
        for duplicate in duplicates:
            run.discard(duplicate, "duplicate period boundary")
            run.warnings.append(
                f"Collapsed duplicate {duplicate.type.value} at "
                f"{duplicate.video_time_sec}s into a neighbouring period boundary."
            )
        run.remove(duplicates)
        if not slots and (run.anchors or run.events):
            return [PeriodSlot()]
        return slots

    def _hints(self, run: _Run, slots: Sequence[PeriodSlot]) -> list[int | None]:
        if len(slots) == 1 and slots[0].start is None and slots[0].end is None:
            return [_label_mode([*run.anchors, *run.events])]
        return [slot.label_hint() for slot in slots]

    # -------------------------------------------------------------------- periods

    def _build_periods(self, run: _Run, slots: Sequence[PeriodSlot]) -> list[SegmentedPeriod]:
        numbers = number_periods(self._hints(run, slots), self._rules.periods_count)
        evidence = sorted(item.video_time_sec for item in [*run.stoppages, *run.events])
        periods: list[SegmentedPeriod] = []
        for position, (slot, number) in enumerate(zip(slots, numbers, strict=True)):
            previous = periods[-1] if periods else None
            following = slots[position + 1] if position + 1 < len(slots) else None
            start = slot.start or self._infer_start(run, slot, previous, number, evidence)
            end = slot.end or self._infer_end(run, start, following, number, evidence)
            periods.append(
                SegmentedPeriod(
                    period_number=number,
                    start=start,
                    end=end,
                    start_inferred=slot.start is None,
                    end_inferred=slot.end is None,
                )
            )
        return periods

    def _infer_start(
        self,
        run: _Run,
        slot: PeriodSlot,
        previous: SegmentedPeriod | None,
        number: int,
        evidence: Sequence[float],
    ) -> Pass1AnchorCandidate:
        if slot.end is not None:
            upper = slot.end.video_time_sec
        else:
            # Without a known duration every piece of evidence still counts.
            upper = run.total_duration_sec if run.total_duration_sec > 0.0 else math.inf
        if previous is None:
            first = _first_between(evidence, -1.0, upper)
            time_sec = first if first is not None else 0.0
            detail = "first evidence of the period" if first is not None else "start of footage"
        else:
            lower = previous.end.video_time_sec
            first = _first_between(evidence, lower, upper)
            time_sec = lower + self._rules.break_after(previous.period_number)
            if first is not None:
                time_sec = min(time_sec, first)
            time_sec = max(time_sec, lower + _INFERRED_GAP_SEC)
            detail = f"after period {previous.period_number} ended at {lower}s"
        time_sec = min(time_sec, upper - _INFERRED_GAP_SEC) if slot.end is not None else time_sec
        return self._inferred(run, TimeAnchorType.PERIOD_START, time_sec, number, detail)

    def _infer_end(
        self,
        run: _Run,
        start: Pass1AnchorCandidate,
        following: PeriodSlot | None,
        number: int,
        evidence: Sequence[float],
    ) -> Pass1AnchorCandidate:
        lower = start.video_time_sec
        next_start = following.start if following is not None else None
        if next_start is None:
            # Without a known duration every later piece of evidence still counts.
            horizon = run.total_duration_sec + 1.0 if run.total_duration_sec > 0.0 else math.inf
            last = _last_between(evidence, lower, horizon)
            time_sec = last if last is not None else run.total_duration_sec
            detail = "last evidence of the period" if last is not None else "end of footage"
        else:
            upper = next_start.video_time_sec
            last = _last_between(evidence, lower, upper - self._rules.period_start_lead_sec)
            time_sec = upper - self._rules.break_after(number)
            if last is not None:
                time_sec = max(time_sec, last)
            time_sec = min(time_sec, upper - _INFERRED_GAP_SEC)
            detail = f"before period start at {upper}s"
        time_sec = max(time_sec, lower + _INFERRED_GAP_SEC)
        if run.total_duration_sec > 0.0:
            # Inferred anchors are rounded to milliseconds, so clamp to the last whole
            # millisecond of the footage; a span that no longer fits is left to the
            # zero-active-time fallback.
            time_sec = min(time_sec, _floor_ms(run.total_duration_sec))
        return self._inferred(run, TimeAnchorType.PERIOD_END, time_sec, number, detail)

    @staticmethod
    def _inferred(
        run: _Run, anchor_type: TimeAnchorType, time_sec: float, number: int, detail: str
    ) -> Pass1AnchorCandidate:
        anchor = Pass1AnchorCandidate(
            video_time_sec=round(max(0.0, time_sec), _TIME_DECIMALS),
            period_number=number,
            type=anchor_type,
            confidence=_INFERRED_CONFIDENCE,
            needs_review=True,
            evidence=f"{PERIOD_BOUNDARY_INFERRED}: inferred from the {detail}.",
        )
        run.anchors.append(anchor)
        run.warnings.append(
            f"Period {number}: inferred missing {anchor_type.value} at {anchor.video_time_sec}s "
            f"({detail}); flagged for review."
        )
        return anchor

    # -------------------------------------------------------------------- assignment

    @staticmethod
    def _assign_stoppages(run: _Run, periods: Sequence[SegmentedPeriod]) -> None:
        outside: list[Pass1AnchorCandidate] = []
        for anchor in run.stoppages:
            period = _containing(periods, anchor.video_time_sec)
            if period is None:
                outside.append(anchor)
                run.discard(anchor, "outside every period")
                run.warnings.append(
                    f"Discarded {anchor.type.value} at {anchor.video_time_sec}s: outside every "
                    "period."
                )
                continue
            anchor.period_number = period.period_number
        run.remove(outside)

    def _assign_events(self, run: _Run, periods: Sequence[SegmentedPeriod]) -> None:
        lead = self._rules.period_start_lead_sec
        for event in run.events:
            time_sec = event.video_time_sec
            period = _containing(periods, time_sec) or _led_by(periods, time_sec, lead)
            if period is None:
                period = _nearest(periods, time_sec)
                _flag_event(event, OUTSIDE_PERIOD_REASON)
                run.warnings.append(
                    f"Event '{event.definition.short_name}' at {time_sec}s lies outside every "
                    f"period; kept in period {period.period_number} and flagged for review."
                )
            event.period_number = period.period_number

    @staticmethod
    def _finalize_anchors(run: _Run, periods: Sequence[SegmentedPeriod]) -> None:
        for period in periods:
            period.start.period_number = period.period_number
            period.end.period_number = period.period_number
        for prune, reason in (
            (
                prune_superseded_stoppage_starts,
                "unpaired StoppageStart superseded by a later start",
            ),
            (prune_orphan_stoppage_ends, "orphan StoppageEnd without a preceding start"),
        ):
            kept, warnings = prune(run.anchors)
            kept_ids = {id(anchor) for anchor in kept}
            for anchor in run.anchors:
                if id(anchor) not in kept_ids:
                    run.discard(anchor, reason)
            run.anchors = kept
            run.warnings.extend(warnings)

    # -------------------------------------------------------------------- safety

    def _enforce_active_time(self, run: _Run, periods: Sequence[SegmentedPeriod]) -> None:
        """Guarantee that every emitted period has active play time (or no anchors at all)."""
        for period in periods:
            period.active_sec = self._active_seconds(run, period)
            if period.active_sec > 0.0:
                continue
            self._drop_period_anchors(run, period, stoppages_only=True)
            period.active_sec = self._active_seconds(run, period)
            if period.active_sec <= 0.0:
                self._drop_period_anchors(run, period, stoppages_only=False)
                period.anchored = False
            for event in run.events:
                if event.period_number == period.period_number:
                    _flag_event(event, PERIOD_ZERO_ACTIVE_TIME_REASON)

    @staticmethod
    def _active_seconds(run: _Run, period: SegmentedPeriod) -> float:
        return clean_active_seconds(
            a for a in run.anchors if a.period_number == period.period_number
        )

    @staticmethod
    def _drop_period_anchors(run: _Run, period: SegmentedPeriod, *, stoppages_only: bool) -> None:
        def removable(anchor: Pass1AnchorCandidate) -> bool:
            if anchor.period_number != period.period_number:
                return False
            return not stoppages_only or anchor.type not in _BOUNDARY_TYPES

        dropped = [a for a in run.anchors if removable(a)]
        if not dropped:
            return
        scope = "stoppage anchors" if stoppages_only else "anchors"
        for anchor in dropped:
            run.discard(anchor, f"period {period.period_number} had no active play time")
        run.remove(dropped)
        run.warnings.append(
            f"Period {period.period_number}: no active play time between its anchors; dropped "
            f"{len(dropped)} {scope} so clean-time normalization cannot fail; its events are "
            "flagged for review."
        )

    def _check_period_count(self, run: _Run, periods: Sequence[SegmentedPeriod]) -> None:
        extra = [p for p in periods if p.period_number > self._rules.periods_count]
        for period in extra:
            period.start.needs_review = True
            period.end.needs_review = True
        if extra:
            run.warnings.append(
                f"Segmented {len(periods)} periods although the match has "
                f"{self._rules.periods_count}; flagged the extra period boundaries for review."
            )


def _floor_ms(time_sec: float) -> float:
    """Largest millisecond-grid time that is not after ``time_sec``.

    The result is already rounded to the grid, so rounding it again never moves it past
    ``time_sec``. Binary floating point can put the scaled value just below a grid point
    (``100.001 * 1000``), so the next grid point is taken whenever it still fits.
    """
    step = 10.0**-_TIME_DECIMALS
    candidate = round(math.floor(time_sec / step) * step, _TIME_DECIMALS)
    following = round(candidate + step, _TIME_DECIMALS)
    if following <= time_sec:
        return following
    return candidate if candidate <= time_sec else round(candidate - step, _TIME_DECIMALS)


def _first_between(times: Sequence[float], lower: float, upper: float) -> float | None:
    return next((t for t in times if lower < t < upper), None)


def _last_between(times: Sequence[float], lower: float, upper: float) -> float | None:
    return next((t for t in reversed(times) if lower < t < upper), None)


def period_number_at(
    periods: Sequence[SegmentedPeriod], time_sec: float, lead_sec: float = 0.0
) -> int | None:
    """Period an event at ``time_sec`` is assigned to (``None`` without any period).

    Same rule as :meth:`PeriodSegmenter.segment`: the containing period, else the period whose
    start follows within ``lead_sec``, else the nearest period.
    """
    if not periods:
        return None
    period = (
        _containing(periods, time_sec)
        or _led_by(periods, time_sec, lead_sec)
        or _nearest(periods, time_sec)
    )
    return period.period_number


def _containing(periods: Sequence[SegmentedPeriod], time_sec: float) -> SegmentedPeriod | None:
    return next((p for p in periods if p.contains(time_sec)), None)


def _nearest(periods: Sequence[SegmentedPeriod], time_sec: float) -> SegmentedPeriod:
    """Period closest to ``time_sec`` (the earlier one on a tie)."""
    distances = [period.distance_to(time_sec) for period in periods]
    return periods[distances.index(min(distances))]


def _led_by(
    periods: Sequence[SegmentedPeriod], time_sec: float, lead_sec: float
) -> SegmentedPeriod | None:
    """Period whose start follows ``time_sec`` within ``lead_sec`` (e.g. a sprint swim-off)."""
    return next(
        (
            p
            for p in periods
            if p.start.video_time_sec - lead_sec <= time_sec < p.start.video_time_sec
        ),
        None,
    )


def _flag_event(event: Pass1EventCandidate, reason: str) -> None:
    event.needs_review = True
    if reason not in event.review_reasons:
        event.review_reasons.append(reason)
