"""Match-level goal orientation: which goal the tracked team defends in every period.

Gemini reports the attack direction independently for every Pass 1 chunk, so that value is
noisy and misses the half-time end swap. This module resolves ONE orientation bit for the whole
match (the goal the tracked team defends in period 1) and derives every period from it with the
sport's end-swap rule. Resolution order:

1. Runtime hint (``RuntimeHints.period1_defended_side``): authoritative.
2. Sprint line-up observations at the period starts, combined under the swap rule.
3. Per-chunk Pass 1 directions, only to break a tie between line-up observations. They are never
   the sole source: voting from per-chunk or per-event labels picks the wrong side on real
   matches, so without line-up evidence the orientation stays unresolved.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from itertools import pairwise
from typing import Any

from video_analyzer.pass1.models import (
    AttackDirection,
    GoalSide,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.schemas.draft import TimeAnchorType

ORIENTATION_UNRESOLVED: str = "ORIENTATION_UNRESOLVED"
"""Diagnostic and review reason used when no orientation could be resolved."""

_SIDES: tuple[GoalSide, GoalSide] = ("left", "right")
_HINT_CONFIDENCE: float = 1.0
# A tie-break never claims more than this confidence: the line-up evidence itself was even.
_TIE_BREAK_CONFIDENCE_CAP: float = 0.5
_VOTE_EPSILON: float = 1e-9


class OrientationSource(StrEnum):
    """Where the match orientation came from."""

    RUNTIME_HINT = "runtime_hint"
    SPRINT_LINEUP = "sprint_lineup"
    PASS1_TIE_BREAK = "pass1_tie_break"
    UNRESOLVED = "unresolved"


def opposite_side(side: GoalSide) -> GoalSide:
    """Return the other goal."""
    return "right" if side == "left" else "left"


def as_goal_side(value: str | None) -> GoalSide | None:
    """Normalize ``left``/``right`` (any case); everything else becomes ``None``."""
    normalized = (value or "").strip().casefold()
    return next((side for side in _SIDES if side == normalized), None)


def is_swapped(period_number: int, ends_swap_after_period: int | None) -> bool:
    """True when ``period_number`` is played at the ends opposite to period 1."""
    return ends_swap_after_period is not None and period_number > ends_swap_after_period


@dataclass(frozen=True, slots=True)
class PeriodSideObservation:
    """Evidence that the tracked team defends ``defended_side`` in ``period_number``."""

    period_number: int
    defended_side: GoalSide
    weight: float = 1.0

    def period1_side(self, ends_swap_after_period: int | None) -> GoalSide:
        """The period-1 defended side this observation implies under the swap rule."""
        if is_swapped(self.period_number, ends_swap_after_period):
            return opposite_side(self.defended_side)
        return self.defended_side


@dataclass(frozen=True, slots=True)
class MatchOrientation:
    """The goal the tracked team defends in period 1, plus the end-swap rule.

    Attributes:
        period1_defended_side: Defended goal in period 1, ``None`` when unresolved.
        ends_swap_after_period: Last period before the ends change (``None``: never).
        source: How the orientation was resolved.
        confidence: Certainty between 0.0 and 1.0 (0.0 when unresolved).
    """

    period1_defended_side: GoalSide | None
    ends_swap_after_period: int | None
    source: OrientationSource
    confidence: float

    @classmethod
    def unresolved(cls, ends_swap_after_period: int | None) -> MatchOrientation:
        return cls(None, ends_swap_after_period, OrientationSource.UNRESOLVED, 0.0)

    @property
    def is_resolved(self) -> bool:
        return self.period1_defended_side is not None

    def defended_side(self, period_number: int) -> GoalSide | None:
        """Goal the tracked team defends in ``period_number`` (``None`` when unresolved)."""
        side = self.period1_defended_side
        if side is None:
            return None
        return (
            opposite_side(side) if is_swapped(period_number, self.ends_swap_after_period) else side
        )

    def attacked_side(self, period_number: int) -> GoalSide | None:
        """Goal the tracked team attacks in ``period_number`` (``None`` when unresolved)."""
        defended = self.defended_side(period_number)
        return opposite_side(defended) if defended is not None else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "period1DefendedSide": self.period1_defended_side,
            "endsSwapAfterPeriod": self.ends_swap_after_period,
            "source": self.source.value,
            "confidence": round(self.confidence, 4),
        }


def _signed_vote(
    observations: Iterable[PeriodSideObservation], ends_swap_after_period: int | None
) -> tuple[float, float]:
    """Return ``(signed, total)`` weights; positive ``signed`` means period 1 defends LEFT."""
    signed = total = 0.0
    for item in observations:
        weight = max(0.0, item.weight) if math.isfinite(item.weight) else 0.0
        total += weight
        signed += weight if item.period1_side(ends_swap_after_period) == "left" else -weight
    return signed, total


def _vote_side(signed: float) -> GoalSide | None:
    if abs(signed) <= _VOTE_EPSILON:
        return None
    return "left" if signed > 0 else "right"


def resolve_match_orientation(
    *,
    ends_swap_after_period: int | None,
    hint: str | None = None,
    lineup: Sequence[PeriodSideObservation] = (),
    pass1: Sequence[PeriodSideObservation] = (),
) -> MatchOrientation:
    """Resolve the match orientation (see the module docstring for the order).

    Args:
        ends_swap_after_period: The sport's end-swap rule.
        hint: Runtime hint for the period-1 defended goal (``left``/``right``).
        lineup: Sprint line-up observations, one per period start that showed a line-up.
        pass1: Per-chunk Pass 1 directions, used only to break a line-up tie.
    """
    hinted = as_goal_side(hint)
    if hinted is not None:
        return MatchOrientation(
            hinted, ends_swap_after_period, OrientationSource.RUNTIME_HINT, _HINT_CONFIDENCE
        )
    signed, total = _signed_vote(lineup, ends_swap_after_period)
    if total <= 0.0:
        # Without any line-up evidence Pass 1 labels alone must never decide.
        return MatchOrientation.unresolved(ends_swap_after_period)
    side = _vote_side(signed)
    if side is not None:
        return MatchOrientation(
            side, ends_swap_after_period, OrientationSource.SPRINT_LINEUP, abs(signed) / total
        )
    return _tie_break(pass1, ends_swap_after_period)


def _tie_break(
    pass1: Sequence[PeriodSideObservation], ends_swap_after_period: int | None
) -> MatchOrientation:
    signed, total = _signed_vote(pass1, ends_swap_after_period)
    side = _vote_side(signed)
    if side is None or total <= 0.0:
        return MatchOrientation.unresolved(ends_swap_after_period)
    confidence = _TIE_BREAK_CONFIDENCE_CAP * abs(signed) / total
    return MatchOrientation(
        side, ends_swap_after_period, OrientationSource.PASS1_TIE_BREAK, confidence
    )


# ------------------------------------------------------------------------------------------
# Period lookup by time (before the final segmentation)
# ------------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PeriodTimeline:
    """Chronological ``PeriodStart`` times used to place a moment in a period by time.

    Built from reconciled anchors (their period numbers are already chronological) so that the
    verifier can be told the resolved side before the final post-verification segmentation.
    """

    starts: tuple[tuple[float, int], ...]
    lead_sec: float = 0.0

    @classmethod
    def from_anchors(
        cls, anchors: Iterable[Pass1AnchorCandidate], lead_sec: float = 0.0
    ) -> PeriodTimeline:
        starts = sorted(
            (anchor.video_time_sec, anchor.period_number)
            for anchor in anchors
            if anchor.type == TimeAnchorType.PERIOD_START
        )
        return cls(starts=tuple(starts), lead_sec=max(0.0, lead_sec))

    def is_plausible(self, min_gap_sec: float) -> bool:
        """True when the starts can be real period starts of one match.

        Consecutive starts closer than ``min_gap_sec`` (a nominal period) or numbers that do not
        increase with time reveal a false or duplicated start that verification may still drop,
        which would renumber every later period.
        """
        return all(
            later_sec - earlier_sec >= min_gap_sec and later_number > earlier_number
            for (earlier_sec, earlier_number), (later_sec, later_number) in pairwise(self.starts)
        )

    def without_start(self, index: int) -> PeriodTimeline:
        """The timeline if verification dropped start ``index``: later periods move down one."""
        kept = [
            (start_sec, number if position < index else number - 1)
            for position, (start_sec, number) in enumerate(self.starts)
            if position != index
        ]
        return PeriodTimeline(starts=tuple(kept), lead_sec=self.lead_sec)

    def stable_defended_side(
        self, time_sec: float, orientation: MatchOrientation
    ) -> GoalSide | None:
        """The defended side at ``time_sec`` if dropping any single start cannot change it.

        Every provisional start is still unverified, so a side is only given out when it is
        the same on this timeline and on each timeline with one start removed.
        """
        timelines = [self, *(self.without_start(i) for i in range(len(self.starts)))]
        sides = {
            orientation.defended_side(period) if period is not None else None
            for period in (timeline.period_at(time_sec) for timeline in timelines)
        }
        return sides.pop() if len(sides) == 1 else None

    def period_at(self, time_sec: float) -> int | None:
        """Period of the latest start at or before ``time_sec`` (lead included).

        Moments before the first start belong to the first period; ``None`` without any start.
        """
        if not self.starts:
            return None
        number = self.starts[0][1]
        for start_sec, period_number in self.starts:
            if start_sec - self.lead_sec > time_sec:
                break
            number = period_number
        return number


def pass1_observations(
    directions: Iterable[tuple[float, AttackDirection]], timeline: PeriodTimeline
) -> list[PeriodSideObservation]:
    """Turn per-chunk ``(start_sec, attack_direction)`` reports into side observations."""
    observations: list[PeriodSideObservation] = []
    for start_sec, direction in directions:
        attacked = as_goal_side(direction)
        period = timeline.period_at(start_sec)
        if attacked is None or period is None:
            continue
        observations.append(PeriodSideObservation(period, opposite_side(attacked)))
    return observations


def annotate_events(
    events: Iterable[Pass1EventCandidate],
    orientation: MatchOrientation,
    period_of: PeriodTimeline | None = None,
) -> None:
    """Store the resolved defended side (and its period) on every event.

    Args:
        period_of: Provisional timeline placing each event before the final segmentation; an
            event only gets a side that no single dropped start could change. ``None`` uses the
            event's own (already segmented) ``period_number``.
    """
    for event in events:
        if period_of is None:
            period: int | None = event.period_number
            side = orientation.defended_side(event.period_number)
        else:
            period = period_of.period_at(event.video_time_sec)
            side = period_of.stable_defended_side(event.video_time_sec, orientation)
        event.orientation_defended_side = side
        event.orientation_period_number = period if side is not None else None
