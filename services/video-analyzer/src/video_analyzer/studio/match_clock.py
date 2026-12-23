"""Periods on the review video: where each one is shown and how its play time runs."""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from itertools import groupby

from video_analyzer.pass1.dead_time_filter import build_stoppage_intervals
from video_analyzer.pass1.goal_linker import Interval, active_time_between
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import DraftTimeAnchor, TimeAnchorType
from video_analyzer.studio.project_models import StudioSegmentMap

# Play times are rounded to milliseconds.
_TIME_TOLERANCE_SEC = 0.001


@dataclass(frozen=True, slots=True)
class PeriodSpan:
    """The part of the review video that shows one period."""

    period_number: int
    start_sec: float
    end_sec: float
    # Where one recording of the period ends and the next one begins. The camera may have been
    # off in between.
    joins_sec: tuple[float, ...] = ()

    def joins_between(self, first_sec: float, second_sec: float) -> tuple[float, ...]:
        """Return the joins after the first moment and not after the second one."""
        return tuple(join for join in self.joins_sec if first_sec < join <= second_sec)


class MatchPeriods:
    """The periods that the review video shows, in order."""

    def __init__(self, segment_map: StudioSegmentMap) -> None:
        self.spans: tuple[PeriodSpan, ...] = tuple(_period_spans(segment_map))
        self._starts = [span.start_sec for span in self.spans]

    def at(self, video_time_sec: float) -> PeriodSpan:
        """Return the period shown at a moment; the border of two belongs to the later one."""
        return self.spans[max(0, bisect_right(self._starts, video_time_sec) - 1)]

    def span(self, period_number: int) -> PeriodSpan | None:
        """Return where a period is shown, or ``None`` if there is no recording of it."""
        return next((span for span in self.spans if span.period_number == period_number), None)


def _period_spans(segment_map: StudioSegmentMap) -> Iterator[PeriodSpan]:
    for period_number, group in groupby(segment_map.segments, key=lambda s: s.period_number):
        first, *others = group
        last = others[-1] if others else first
        yield PeriodSpan(
            period_number=period_number,
            start_sec=first.stitched_start_sec,
            end_sec=last.stitched_end_sec,
            joins_sec=tuple(segment.stitched_start_sec for segment in others),
        )


@dataclass(frozen=True, slots=True)
class PeriodClock:
    """Play time of one period: the time of the video without the stoppages."""

    start_sec: float
    end_sec: float
    # In time order; the last one is infinite if play never resumed.
    stoppages: tuple[Interval, ...] = ()

    @property
    def total_sec(self) -> float:
        """Play time of the whole period."""
        return self.active_at(self.end_sec)

    def active_between(self, first_sec: float, second_sec: float) -> float:
        """Return the play time between two moments of the video."""
        return active_time_between(self.stoppages, first_sec, second_sec)

    def active_at(self, video_time_sec: float) -> float:
        """Return the play time from the start of the period to a moment of the video."""
        return self.active_between(self.start_sec, video_time_sec)

    def time_at(self, active_sec: float, *, after_stoppage: bool = False) -> float:
        """Return the moment of the video at which this much play time has passed.

        Args:
            active_sec: Play time since the start of the period.
            after_stoppage: When play stands still at that moment, return the time at which it
                resumes instead of the time at which it stopped.
        """
        position, remaining = self.start_sec, max(0.0, active_sec)
        slack = -_TIME_TOLERANCE_SEC if after_stoppage else _TIME_TOLERANCE_SEC
        for stopped_sec, resumed_sec in self.stoppages:
            run = max(0.0, stopped_sec - position)
            if remaining <= run + slack:
                break
            remaining = max(0.0, remaining - run)
            position = max(position, resumed_sec)
        return min(self.end_sec, position + remaining)


def period_clocks(anchors: Sequence[Pass1AnchorCandidate]) -> dict[int, PeriodClock]:
    """Return the clock of every period that has both a start and an end."""
    stoppages = build_stoppage_intervals(anchors)
    starts = _boundary_times(anchors, TimeAnchorType.PERIOD_START)
    ends = _boundary_times(anchors, TimeAnchorType.PERIOD_END)
    return {
        period: PeriodClock(starts[period], ends[period], tuple(sorted(stoppages.get(period, ()))))
        for period in sorted(starts.keys() & ends.keys())
    }


def clocks_of_draft(anchors: Iterable[DraftTimeAnchor]) -> dict[int, PeriodClock]:
    """Return the clocks of the periods from the time anchors of a draft."""
    return period_clocks(
        [
            Pass1AnchorCandidate(
                video_time_sec=anchor.video_time_sec,
                period_number=anchor.period_number,
                type=TimeAnchorType(anchor.type),
                confidence=anchor.confidence,
            )
            for anchor in anchors
        ]
    )


def _boundary_times(
    anchors: Sequence[Pass1AnchorCandidate], boundary: TimeAnchorType
) -> dict[int, float]:
    return {a.period_number: a.video_time_sec for a in anchors if a.type == boundary}
