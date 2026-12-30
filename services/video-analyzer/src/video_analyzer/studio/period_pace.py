"""How the clean time of the paper protocol runs on the review video."""

from __future__ import annotations

import math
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

WHISTLE_WINDOW_SEC = 5.0
"""Largest time between an event and the whistle for it."""
UNSEEN_STOPPAGE_SEC = 45.0
"""Usual length of a stoppage after a goal, a penalty foul or a timeout."""
COST_SCALE = 10.0
"""Cost of a drift as large as the tolerance."""
_BASE_TOLERANCE_SEC = 15.0
_TOLERANCE_PER_CLEAN_SEC = 0.25
_MAX_COST = 2.25 * COST_SCALE
# Nobody announces every delay, so a long one alone does not disprove what play stopped for.
_MAX_DELAY_COST = 1.0 * COST_SCALE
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


def _tolerance(clean_sec: float) -> float:
    """Return how much the play time may usually differ from what the clean time explains."""
    return _BASE_TOLERANCE_SEC + _TOLERANCE_PER_CLEAN_SEC * clean_sec


def _is_delayed(clean_sec: float, play_sec: float) -> bool:
    """Tell whether play must have stood still for long without anybody announcing it."""
    return play_sec - _DEFAULT_RATE * clean_sec > _tolerance(clean_sec)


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
        stops_clean_sec: Sequence[float] = (),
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
            stops_clean_sec: Clean times at which the protocol stops the play.
        """
        self._span = span
        self._clock = clock
        self._first = Knot(0.0, clock.start_sec)
        self._last = Knot(nominal_sec, clock.end_sec)
        self._sees_start = sees_start
        self._sees_end = sees_end
        self._stops_clean_sec = stops_clean_sec
        self.rate = self._measure(known)

    def _measure(self, known: Sequence[Knot]) -> float:
        """Return the play time per clean second."""
        knots = [
            *([self._first] if self._sees_start else []),
            *known,
            *([self._last] if self._sees_end else []),
        ]
        # The camera may have missed some of the play at a join.
        measured = [
            (second.clean_sec - first.clean_sec, self._play_between(first, second))
            for first, second in pairwise(knots)
            if not self._has_join(first, second)
        ]
        # One long delay says nothing about the pace of the rest.
        usual = [(clean, play) for clean, play in measured if not _is_delayed(clean, play)]
        clean_sec = sum(clean for clean, _ in usual)
        if clean_sec >= _MIN_MEASURED_SEC:
            return min(max(sum(play for _, play in usual) / clean_sec, _MIN_RATE), _MAX_RATE)
        whole = self._play_between(self._first, self._last) / self._last.clean_sec
        # A recording that is long enough for the whole period probably shows all of it.
        return min(_DEFAULT_RATE, whole) if whole >= _MIN_RATE else _DEFAULT_RATE

    def _play_between(self, first: Knot, second: Knot) -> float:
        """Return the play time between two moments without the stoppages that nobody noticed.

        A timeout without an anchor would otherwise make the whole period look slow.
        """
        expected = sum(first.clean_sec <= t < second.clean_sec for t in self._stops_clean_sec)
        noticed = sum(
            first.video_sec <= stopped_sec < second.video_sec
            for stopped_sec, _ in self._clock.stoppages
        )
        unseen_sec = UNSEEN_STOPPAGE_SEC * max(0, expected - noticed)
        return self._active_between(first, second) - unseen_sec

    # ------------------------------------------------------------- how likely are two moments

    def cost_between(
        self, first: Knot, second: Knot, spare_sec: float = 0.0, *, may_be_late: bool = False
    ) -> float | None:
        """Return how much speaks against two moments of the period being right together.

        Args:
            first: Earlier moment.
            second: Later moment.
            spare_sec: Dead time between them that no anchor marks.
            may_be_late: The second moment is certain enough to believe in a long delay before
                it. Play that is too short for the clean time still rules it out.

        Returns:
            A cost on the scale of :data:`COST_SCALE`, or ``None`` if it cannot be.
        """
        cost = self._cost(first, second, self._has_join(first, second), spare_sec)
        if cost is not None and may_be_late and self._drift(first, second) > 0:
            return min(cost, _MAX_DELAY_COST)
        return None if cost is None or cost > _MAX_COST else cost

    def cost_from_start(self, knot: Knot, spare_sec: float = 0.0) -> float | None:
        """Return how much the start of the period speaks against a moment."""
        return self._edge_cost(self._first, knot, self._sees_start, spare_sec)

    def cost_to_end(self, knot: Knot, spare_sec: float = 0.0) -> float | None:
        """Return how much the end of the period speaks against a moment."""
        return self._edge_cost(knot, self._last, self._sees_end, spare_sec)

    def stoppages_between(self, first: Knot | None, second: Knot | None) -> int:
        """Count the known stoppages that begin between two moments, and not right at them.

        Args:
            first: Earlier moment; ``None`` for the start of the period.
            second: Later moment; ``None`` for the end of the period.
        """
        earliest = -math.inf if first is None else first.video_sec + WHISTLE_WINDOW_SEC
        latest = math.inf if second is None else second.video_sec - WHISTLE_WINDOW_SEC
        return sum(earliest < stopped_sec < latest for stopped_sec, _ in self._clock.stoppages)

    def _edge_cost(
        self, first: Knot, second: Knot, sees_edge: bool, spare_sec: float
    ) -> float | None:
        may_miss_footage = not sees_edge or self._has_join(first, second)
        cost = self._cost(first, second, may_miss_footage, spare_sec)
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
        drift = self._drift(first, second)
        if drift > 0:
            drift = max(0.0, drift - spare_sec)
        cost = COST_SCALE * (drift / _tolerance(clean_sec)) ** 2
        if drift < 0 and may_miss_footage:
            return min(cost / _GAP_COST_DIVISOR, _MAX_GAP_COST)
        return cost

    def _drift(self, first: Knot, second: Knot) -> float:
        """Return how much more play the video shows than the clean time explains."""
        expected = self.rate * (second.clean_sec - first.clean_sec)
        return self._active_between(first, second) - expected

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
