"""Monotonic matching of protocol rows with what was seen in the video."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import accumulate, pairwise

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.studio.period_pace import UNSEEN_STOPPAGE_SEC, Knot, PeriodPace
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
        is_backed: Whether play stopped for the action that was seen.
    """

    position: int
    knot: Knot
    score: float
    event: PhysicalEvent | None = None
    whistle: Pass1AnchorCandidate | None = None
    spare_sec: float = 0.0
    is_backed: bool = False

    @property
    def claims(self) -> frozenset[int]:
        """Identities of what the row claims in the video; no other row can have it."""
        return frozenset(id(thing) for thing in (self.event, self.whistle) if thing is not None)

    def shows_same_as(self, other: Sighting) -> bool:
        """Tell whether two rows claim the same thing in the video."""
        return not self.claims.isdisjoint(other.claims)


class RowStoppages:
    """Tells how much dead time the rows without a sighting account for."""

    def __init__(self, stops_play: Iterable[bool] = ()) -> None:
        """Remember which rows of the period stop the play, in the order of the rows."""
        self._count_before = [0, *accumulate(int(stops) for stops in stops_play)]

    def unseen_sec(
        self, first: Sighting | None, second: Sighting | None, pace: PeriodPace
    ) -> float:
        """Return the dead time between two sightings that neither they nor an anchor explain.

        Args:
            first: Earlier sighting; ``None`` for the start of the period.
            second: Later sighting; ``None`` for the end of the period.
            pace: Knows the stoppages that were noticed.
        """
        last = len(self._count_before) - 1
        begin = 0 if first is None else min(first.position + 1, last)
        end = last if second is None else min(second.position, last)
        rows = self._count_before[end] - self._count_before[begin]
        if rows <= 0:
            return 0.0
        noticed = pace.stoppages_between(first and first.knot, second and second.knot)
        return UNSEEN_STOPPAGE_SEC * max(0, rows - noticed)


@dataclass(frozen=True, slots=True)
class PeriodFit:
    """Judges how well sightings of a period fit together."""

    pace: PeriodPace
    stoppages: RowStoppages = field(default_factory=RowStoppages)

    def cost_to(self, sighting: Sighting, before: Sighting | None) -> float | None:
        """Return what speaks against a sighting after another one, or as the first one."""
        unseen_sec = self.stoppages.unseen_sec(before, sighting, self.pace)
        if before is None:
            return self.pace.cost_from_start(sighting.knot, unseen_sec)
        return self.pace.cost_between(
            before.knot,
            sighting.knot,
            before.spare_sec + unseen_sec,
            may_be_late=sighting.is_backed,
        )

    def cost_after(self, last: Sighting) -> float | None:
        """Return what speaks against a sighting as the last one of the period."""
        unseen_sec = self.stoppages.unseen_sec(last, None, self.pace)
        return self.pace.cost_to_end(last.knot, last.spare_sec + unseen_sec)

    def value_of(self, chain: Sequence[Sighting]) -> float | None:
        """Return what speaks for all sightings minus what speaks against them.

        Returns:
            The value, 0 for an empty chain, or ``None`` if the sightings cannot all be right.
        """
        if not chain:
            return 0.0
        costs = [
            self.cost_to(chain[0], None),
            *(self.cost_to(second, first) for first, second in pairwise(chain)),
            self.cost_after(chain[-1]),
        ]
        known = [cost for cost in costs if cost is not None]
        if len(known) < len(costs):
            return None
        return sum(sighting.score for sighting in chain) - sum(known)


@dataclass(frozen=True, slots=True)
class _Chain:
    """Sightings of several rows in order, linked from the last one to the first.

    Attributes:
        last: Last sighting.
        total: What speaks for the sightings minus what speaks against them.
        before: The sightings before the last one.
        taken: What the chain has claimed and a later sighting could claim again.
    """

    last: Sighting
    total: float
    before: _Chain | None
    taken: frozenset[int]

    def sightings(self) -> Iterator[Sighting]:
        """Return the sightings from the last one to the first."""
        chain: _Chain | None = self
        while chain is not None:
            yield chain.last
            chain = chain.before


def match_in_order(sightings: Sequence[Sighting], fit: PeriodFit) -> list[Sighting]:
    """Choose the best sightings whose order in the video is the order in the protocol.

    Every row gets at most one sighting, and nothing in the video is used for two rows. A row
    without a good sighting is left out, so that a wrong one never pulls the other rows away.

    Args:
        sightings: All pairs of a row and something that may show it.
        fit: Tells how well the times of two sightings fit together.

    Returns:
        The chosen sightings in the order of the rows.
    """
    last_sec = _last_moments(sightings)
    chains: list[_Chain] = []
    for sighting in sorted(sightings, key=lambda s: (s.position, s.knot.video_sec)):
        chains += _best_chains_to(sighting, chains, last_sec, fit)
    best = _best_at_end(chains, fit)
    return [] if best is None else [*best.sightings()][::-1]


def _last_moments(sightings: Iterable[Sighting]) -> dict[int, float]:
    """Return the latest moment of every claim."""
    by_time = sorted(sightings, key=lambda s: s.knot.video_sec)
    return {claim: s.knot.video_sec for s in by_time for claim in s.claims}


def _best_chains_to(
    sighting: Sighting,
    chains: Iterable[_Chain],
    last_sec: Mapping[int, float],
    fit: PeriodFit,
) -> Iterable[_Chain]:
    """Return the best chains that end with a sighting.

    What a chain has taken decides which sightings can still follow. So the best chain for every
    different set of claims is kept; nearly always there is only one such set.

    Args:
        sighting: The sighting at the end of the chains.
        chains: The best chains to all sightings before it.
        last_sec: Latest moment of every claim.
        fit: Tells how well the times of two sightings fit together.
    """
    claims = sighting.claims
    best: dict[frozenset[int], _Chain] = {}
    for before in (None, *(chain for chain in chains if chain.taken.isdisjoint(claims))):
        total = _total_with(sighting, before, fit)
        if total is None:
            continue
        taken = claims if before is None else claims | before.taken
        taken = frozenset(c for c in taken if last_sec[c] >= sighting.knot.video_sec)
        if taken not in best or total > best[taken].total:
            best[taken] = _Chain(sighting, total, before, taken)
    return best.values()


def _total_with(sighting: Sighting, before: _Chain | None, fit: PeriodFit) -> float | None:
    """Return the total of a chain after adding a sighting, or ``None`` if that cannot be."""
    if before is None:
        cost = fit.cost_to(sighting, None)
        return None if cost is None else sighting.score - cost
    last = before.last
    if last.position == sighting.position or last.knot.video_sec > sighting.knot.video_sec:
        return None
    cost = fit.cost_to(sighting, last)
    return None if cost is None else before.total + sighting.score - cost


def _best_at_end(chains: Iterable[_Chain], fit: PeriodFit) -> _Chain | None:
    """Return the best chain of the whole period; ``None`` if no chain is better than none."""
    best, result = 0.0, None
    for chain in chains:
        cost = fit.cost_after(chain.last)
        if cost is not None and chain.total - cost > best:
            best, result = chain.total - cost, chain
    return result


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
