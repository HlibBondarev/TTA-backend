"""Timestamps of protocol events that the review video does not show.

TTA orders the events of a match by their timestamps, and all of them need one. Such an event has
no time in the video, so it gets a moment right at the place where it is missing: at the edge of a
recording, or where one recording ends and the next one begins.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from itertools import groupby

from video_analyzer.studio.aligned_match import PlacedRow
from video_analyzer.studio.match_clock import MatchPeriods

_STEP_SEC = 0.001
_FAR_SEC = 1.0

_Place = tuple[float, bool]
"""A moment of the video, and whether the events belong right before it or right after it."""


def times_outside_video(
    rows: Iterable[PlacedRow], periods: MatchPeriods, shown_sec: Iterable[float]
) -> dict[int, float]:
    """Return a time for every row without one, so that the events stay in the match order.

    Args:
        rows: All rows of the protocol in match order.
        periods: Periods that the video shows.
        shown_sec: Times of all events that the video shows.

    Returns:
        Times by row index. They only order the events and never point at a frame. A period that
        nobody recorded before the first one gets negative times.
    """
    shown = sorted(shown_sec)
    video_end_sec = periods.spans[-1].end_sec
    places: dict[_Place, list[int]] = defaultdict(list)
    latest_sec = -math.inf  # Of the rows so far.
    for period_number, group in groupby(rows, key=lambda placed: placed.row.period_number):
        period_rows = list(group)
        for position, placed in enumerate(period_rows):
            if placed.video_time_sec is None:
                place = _place(period_number, position, period_rows, periods)
                place = _in_order(place, latest_sec, shown, video_end_sec)
                places[place].append(placed.row.row_index)
            else:
                latest_sec = max(latest_sec, placed.video_time_sec)
    return {
        row_index: time_sec
        for place, indexes in places.items()
        for row_index, time_sec in zip(indexes, _spread(place, len(indexes), shown), strict=True)
    }


def _place(
    period_number: int, position: int, rows: Sequence[PlacedRow], periods: MatchPeriods
) -> _Place:
    """Return where the video misses a row.

    If its period was recorded, that is inside the recording. There the clean time of the row also
    helps TTA to estimate the clean times of the events next to it.
    """
    span = periods.span(period_number)
    if span is None:
        later = [s.start_sec for s in periods.spans if s.period_number > period_number]
        return (later[0], True) if later else (periods.spans[-1].end_sec, False)
    before = [r.video_time_sec for r in rows[:position] if r.video_time_sec is not None]
    after = [r.video_time_sec for r in rows[position:] if r.video_time_sec is not None]
    if not before:
        return span.start_sec, False
    if not after:
        return span.end_sec, True
    joins = span.joins_between(before[-1], after[0])
    return (joins[0] if joins else after[0]), True


def _in_order(
    place: _Place, latest_sec: float, shown_sec: Sequence[float], video_end_sec: float
) -> _Place:
    """Change the side of a place if something is shown at that very moment.

    What is shown at the border of two recordings belongs to the later one, unless it is a row
    that comes before the missing one.
    """
    moment, is_before = place
    is_shown = moment in shown_sec
    if latest_sec >= moment or (is_shown and moment >= video_end_sec):
        return moment, False
    return moment, is_before or is_shown


def _spread(place: _Place, count: int, shown_sec: Sequence[float]) -> list[float]:
    """Return ordered times between a moment and the nearest event on the given side of it."""
    moment, is_before = place
    if is_before:
        limit = max((t for t in shown_sec if t < moment), default=moment - _FAR_SEC)
        step = min(_STEP_SEC, (moment - limit) / (count + 1))
        return [moment - step * (count - index) for index in range(count)]
    limit = min((t for t in shown_sec if t > moment), default=moment + _FAR_SEC)
    step = min(_STEP_SEC, (limit - moment) / (count + 1))
    return [moment + step * (index + 1) for index in range(count)]
