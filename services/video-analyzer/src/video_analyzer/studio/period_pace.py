"""How the clean time of the paper protocol runs on the review video."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from itertools import pairwise

from video_analyzer.studio.match_clock import PeriodClock, PeriodSpan

# The match clock also stands still for a moment at every ordinary foul, which no anchor marks.
# So the play time between the anchors is longer than the clean time: usually by a fifth.
_DEFAULT_RATE = 1.2
_MIN_RATE = 1.0
_MAX_RATE = 1.6
_MIN_MEASURED_SEC = 60.0

COST_SCALE = 10.0
"""Cost of a drift as large as the tolerance."""
_BASE_TOLERANCE_SEC = 15.0
_TOLERANCE_PER_CLEAN_SEC = 0.25
_MAX_COST = 2.25 * COST_SCALE
_MAX_EDGE_COST = 0.8 * COST_SCALE
_MAX_GAP_COST = 0.4 * COST_SCALE
_GAP_COST_DIVISOR = 4.0
# The secretary writes the time of an event down by hand.
_CLOCK_ERROR_SEC = 10.0
# A row that seems to lie just outside a recording is probably at its edge.
_EDGE_SLACK_SEC = 3.0
_EDGE_SLACK_PER_CLEAN_SEC = 0.2


@dataclass(frozen=True, slots=True)
class Knot:
    """A moment whose clean time and place in the video are both known."""

    clean_sec: float
    video_sec: float


class PeriodPace:
    """Relates the clean time of one period to the time of the review video."""

    def __init__(
        self,
        span: PeriodSpan,
        clock: PeriodClock,
        nominal_sec: float,
        *,
        sees_start: bool,
        sees_end: bool,
        known: Sequence[Knot] = (),
    ) -> None:
        """Measure how much play time a clean second takes.

        Args:
            span: Where the video shows the period.
            clock: Play time of the period.
            nominal_sec: Clean duration of a period.
            sees_start: The video shows the start of the period, not only the first moment that
                was recorded.
            sees_end: The same for the end of the period.
            known: Moments between them that are known already, in order.
        """
        self._span = span
        self._clock = clock
        self._first = Knot(0.0, clock.start_sec)
        self._last = Knot(nominal_sec, clock.end_sec)
        self._sees_start = sees_start
        self._sees_end = sees_end
        self.rate = self._measure(known)

    def _measure(self, known: Sequence[Knot]) -> float:
        """Return the play time per clean second."""
        knots = [
            *([self._first] if self._sees_start else []),
            *known,
            *([self._last] if self._sees_end else []),
        ]
        # The camera may have missed some of the play at a join.
        whole_parts = [pair for pair in pairwise(knots) if not self._has_join(*pair)]
        clean_sec = sum(second.clean_sec - first.clean_sec for first, second in whole_parts)
        if clean_sec >= _MIN_MEASURED_SEC:
            play_sec = sum(self._active_between(first, second) for first, second in whole_parts)
            return min(max(play_sec / clean_sec, _MIN_RATE), _MAX_RATE)
        whole = self._clock.total_sec / self._last.clean_sec
        # A recording that is long enough for the whole period probably shows all of it.
        return min(_DEFAULT_RATE, whole) if whole >= _MIN_RATE else _DEFAULT_RATE

    # ------------------------------------------------------------- how likely are two moments

    def cost_between(self, first: Knot, second: Knot, spare_sec: float = 0.0) -> float | None:
        """Return how much speaks against two moments of the period being right together.

        Args:
            first: Earlier moment.
            second: Later moment.
            spare_sec: Dead time after the first moment that no anchor marks.

        Returns:
            A cost on the scale of :data:`COST_SCALE`, or ``None`` if it cannot be.
        """
        cost = self._cost(first, second, self._has_join(first, second), spare_sec)
        return None if cost is None or cost > _MAX_COST else cost

    def cost_from_start(self, knot: Knot) -> float | None:
        """Return how much the start of the period speaks against a moment."""
        return self._edge_cost(self._first, knot, self._sees_start)

    def cost_to_end(self, knot: Knot) -> float | None:
        """Return how much the end of the period speaks against a moment."""
        return self._edge_cost(knot, self._last, self._sees_end)

    def _edge_cost(self, first: Knot, second: Knot, sees_edge: bool) -> float | None:
        cost = self._cost(first, second, not sees_edge or self._has_join(first, second))
        return None if cost is None else min(cost, _MAX_EDGE_COST)

    def _cost(
        self, first: Knot, second: Knot, may_miss_footage: bool, spare_sec: float = 0.0
    ) -> float | None:
        clean_sec = second.clean_sec - first.clean_sec
        if (
            not may_miss_footage
            and second.video_sec - first.video_sec < clean_sec - _CLOCK_ERROR_SEC
        ):
            return None
        drift = self._active_between(first, second) - self.rate * clean_sec
        if drift > 0:
            drift = max(0.0, drift - spare_sec)
        tolerance = _BASE_TOLERANCE_SEC + _TOLERANCE_PER_CLEAN_SEC * clean_sec
        cost = COST_SCALE * (drift / tolerance) ** 2
        if drift < 0 and may_miss_footage:
            return min(cost / _GAP_COST_DIVISOR, _MAX_GAP_COST)
        return cost

    def _has_join(self, first: Knot, second: Knot) -> bool:
        return bool(self._span.joins_between(first.video_sec, second.video_sec))

    def _active_between(self, first: Knot, second: Knot) -> float:
        return self._clock.active_between(first.video_sec, second.video_sec)

    # ------------------------------------------------------------- where is a clean time

    def locate(
        self,
        clean_sec: float,
        left: Knot | None = None,
        right: Knot | None = None,
        *,
        after_stoppage: bool = False,
    ) -> float | None:
        """Return when the video shows a clean time.

        Args:
            clean_sec: Elapsed clean time.
            left: Nearest known moment before it.
            right: Nearest known moment after it.
            after_stoppage: See :meth:`.PeriodClock.time_at`.

        Returns:
            The time in the video, or ``None`` if the camera was off at that moment.
        """
        left = left or (self._first if self._sees_start else None)
        right = right or (self._last if self._sees_end else None)
        active = self._active_at(clean_sec, left, right)
        total = self._clock.total_sec
        nearest = [abs(clean_sec - knot.clean_sec) for knot in (left, right) if knot is not None]
        slack = _EDGE_SLACK_SEC + _EDGE_SLACK_PER_CLEAN_SEC * min(nearest, default=0.0)
        if active is None or not -slack <= active <= total + slack:
            return None
        time_sec = self._clock.time_at(min(max(active, 0.0), total), after_stoppage=after_stoppage)
        earliest = left.video_sec if left else self._clock.start_sec
        latest = right.video_sec if right else self._clock.end_sec
        return min(max(time_sec, earliest), latest)

    def _active_at(self, clean_sec: float, left: Knot | None, right: Knot | None) -> float | None:
        """Return the play time of the video that has passed at a clean time."""
        if left is not None and right is not None:
            return self._active_between_knots(clean_sec, left, right)
        if left is not None:
            passed = self._active_between(self._first, left)
            return passed + self.rate * (clean_sec - left.clean_sec)
        if right is not None:
            passed = self._active_between(self._first, right)
            return passed - self.rate * (right.clean_sec - clean_sec)
        return self.rate * clean_sec

    def _active_between_knots(self, clean_sec: float, left: Knot, right: Knot) -> float | None:
        between = right.clean_sec - left.clean_sec
        passed = self._active_between(self._first, left)
        if between <= 0:
            return passed
        shown = self._active_between(left, right)
        joins = self._span.joins_between(left.video_sec, right.video_sec)
        missing = self.rate * between - shown
        if joins and missing > _CLOCK_ERROR_SEC:
            return self._active_across_joins(clean_sec, left, joins, missing / len(joins))
        return passed + shown * (clean_sec - left.clean_sec) / between

    def _active_across_joins(
        self, clean_sec: float, left: Knot, joins: Sequence[float], missing_sec: float
    ) -> float | None:
        """Walk over the joins at each of which the camera missed the same amount of play."""
        position = left.video_sec
        remaining = self.rate * (clean_sec - left.clean_sec)
        for join in joins:
            run = self._clock.active_between(position, join)
            if remaining <= run:
                break
            remaining -= run + missing_sec
            position = join
            if remaining < 0:
                return None
        return self._clock.active_at(position) + remaining
