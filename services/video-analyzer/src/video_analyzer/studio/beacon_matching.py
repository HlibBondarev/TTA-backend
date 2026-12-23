"""Monotonic matching of protocol rows with what was seen in the video."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.studio.period_pace import Knot, PeriodPace
from video_analyzer.studio.physical_actions import PhysicalEvent

# Two rows of the same clean time may have happened in the other order.
_SAME_MOMENT_SEC = 10.0


@dataclass(frozen=True, slots=True)
class Sighting:
    """Something seen in the video that may be a certain row of the protocol.

    Attributes:
        position: Position of the row among the rows of the period, ordered by clean time.
        knot: Clean time of the row and the time in the video.
        score: How well the two fit.
        event: Action that was seen; ``None`` if only the whistle was noticed.
        whistle: Start of the stoppage that the row caused, if it was noticed.
        spare_sec: Dead time after it that no anchor marks.
    """

    position: int
    knot: Knot
    score: float
    event: PhysicalEvent | None = None
    whistle: Pass1AnchorCandidate | None = None
    spare_sec: float = 0.0

    def shows_same_as(self, other: Sighting) -> bool:
        """Tell whether two rows claim the same thing in the video."""
        if self.whistle is not None and self.whistle is other.whistle:
            return True
        return self.event is not None and self.event is other.event


def match_in_order(sightings: Sequence[Sighting], pace: PeriodPace) -> list[Sighting]:
    """Choose the best sightings whose order in the video is the order in the protocol.

    Every row gets at most one sighting. A row without a good one is left out, so that a wrong
    sighting never pulls the other rows away.

    Args:
        sightings: All pairs of a row and something that may show it.
        pace: Tells how well the times of two sightings fit together.

    Returns:
        The chosen sightings in the order of the rows.
    """
    ordered = sorted(sightings, key=lambda s: (s.position, s.knot.video_sec))
    totals: list[float | None] = []
    links: list[int | None] = []
    for current in range(len(ordered)):
        total, link = _best_way_to(current, ordered, totals, pace)
        totals.append(total)
        links.append(link)
    last = _best_end(ordered, totals, pace)
    chain: list[Sighting] = []
    while last is not None:
        chain.append(ordered[last])
        last = links[last]
    return chain[::-1]


def _best_way_to(
    current: int, ordered: Sequence[Sighting], totals: Sequence[float | None], pace: PeriodPace
) -> tuple[float | None, int | None]:
    """Return the best total of a chain that ends with a sighting, and the sighting before it."""
    sighting = ordered[current]
    cost = pace.cost_from_start(sighting.knot)
    best = None if cost is None else sighting.score - cost
    link: int | None = None
    for index in range(current):
        total = _extended(ordered[index], totals[index], sighting, pace)
        if total is not None and (best is None or total > best):
            best, link = total, index
    return best, link


def _extended(
    earlier: Sighting, total: float | None, sighting: Sighting, pace: PeriodPace
) -> float | None:
    """Return the total of a chain after adding one more sighting, or ``None`` if it cannot be."""
    if (
        total is None
        or earlier.position == sighting.position
        or earlier.knot.video_sec > sighting.knot.video_sec
        or earlier.shows_same_as(sighting)
    ):
        return None
    cost = pace.cost_between(earlier.knot, sighting.knot, earlier.spare_sec)
    return None if cost is None else total + sighting.score - cost


def _best_end(
    ordered: Sequence[Sighting], totals: Sequence[float | None], pace: PeriodPace
) -> int | None:
    """Return the last sighting of the best chain; ``None`` if no chain is better than none."""
    best, last = 0.0, None
    for index, (sighting, total) in enumerate(zip(ordered, totals, strict=True)):
        cost = pace.cost_to_end(sighting.knot)
        if total is not None and cost is not None and total - cost > best:
            best, last = total - cost, index
    return last


def match_same_moments(chain: Sequence[Sighting], sightings: Sequence[Sighting]) -> list[Sighting]:
    """Find the rows that happened at the clean time of a matched row, but in another order.

    The secretary writes two exclusions of one moment in any order.

    Args:
        chain: Result of :func:`match_in_order`.
        sightings: The same pairs that it chose from.

    Returns:
        Sightings of further rows.
    """
    found: list[Sighting] = []
    for sighting in sorted(sightings, key=lambda s: (s.position, -s.score)):
        taken = [*chain, *found]
        if any(t.position == sighting.position or t.shows_same_as(sighting) for t in taken):
            continue
        if any(_is_same_moment(matched.knot, sighting.knot) for matched in chain):
            found.append(sighting)
    return found


def _is_same_moment(first: Knot, second: Knot) -> bool:
    return (
        first.clean_sec == second.clean_sec
        and abs(first.video_sec - second.video_sec) <= _SAME_MOMENT_SEC
    )
