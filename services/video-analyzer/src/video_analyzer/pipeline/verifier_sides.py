"""Resolved sides the verifier may be told before verification has settled the periods.

Every ``PeriodStart`` is still unverified when the verifier runs, and verification can drop any
number of them in one run, which can renumber the periods after them. An event's resolved side is
therefore only handed to the verifier when it is the same in every scenario: each subset of the
unverified starts dropped, segmented by the real :class:`PeriodSegmenter` (with and without the
candidate events as boundary evidence, since verification can drop events too). In practice the
first half keeps its side and the second half relies on the post-segmentation polarity repair.

``PeriodEnd`` anchors are kept in every scenario: they pin the period numbering, and also
enumerating their drops withholds every side, even in period 1. A scenario that leaves no period
boundary at all is skipped: segmentation then emits no periods
and keeps the raw Gemini labels, so there is no period structure a side could be checked against.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from itertools import combinations

from video_analyzer.pass1.models import GoalSide, Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import (
    PeriodRules,
    PeriodSegmenter,
    SegmentedPeriod,
    period_number_at,
)
from video_analyzer.pipeline.orientation import MatchOrientation
from video_analyzer.schemas.draft import TimeAnchorType

MAX_UNVERIFIED_STARTS: int = 8
"""Above this many starts (2^n scenarios) no side is given to the verifier at all."""


def _segment(
    anchors: Sequence[Pass1AnchorCandidate],
    events: Sequence[Pass1EventCandidate],
    rules: PeriodRules,
    duration_sec: float,
) -> list[SegmentedPeriod]:
    """Segment copies, so the candidates handed to the verifier stay untouched."""
    anchor_copies = [replace(anchor) for anchor in anchors]
    event_copies = [replace(event, review_reasons=list(event.review_reasons)) for event in events]
    return PeriodSegmenter(rules).segment(anchor_copies, event_copies, duration_sec).periods


class VerifierSides:
    """Period placements of every scenario verification could still produce."""

    def __init__(
        self, scenarios: Sequence[Sequence[SegmentedPeriod]], lead_sec: float = 0.0
    ) -> None:
        if not scenarios:
            raise ValueError("at least the baseline scenario is required.")
        self._scenarios = [list(periods) for periods in scenarios]
        self._lead_sec = lead_sec

    @classmethod
    def build(
        cls,
        anchors: Sequence[Pass1AnchorCandidate],
        events: Sequence[Pass1EventCandidate],
        rules: PeriodRules,
        duration_sec: float,
    ) -> VerifierSides | None:
        """Segment every scenario; ``None`` when there are too many starts to enumerate.

        The first scenario keeps every start and every event (the provisional baseline).
        """
        starts = [a for a in anchors if a.type == TimeAnchorType.PERIOD_START]
        if len(starts) > MAX_UNVERIFIED_STARTS:
            return None
        others = [a for a in anchors if a.type != TimeAnchorType.PERIOD_START]
        scenarios: list[list[SegmentedPeriod]] = []
        for count in range(len(starts) + 1):
            for dropped in combinations(range(len(starts)), count):
                kept = [start for index, start in enumerate(starts) if index not in dropped]
                for evidence in (events, ()):
                    periods = _segment([*kept, *others], evidence, rules, duration_sec)
                    if periods or not scenarios:
                        scenarios.append(periods)
        return cls(scenarios, rules.period_start_lead_sec)

    @property
    def scenario_count(self) -> int:
        return len(self._scenarios)

    def period_at(self, time_sec: float) -> int | None:
        """Provisional period of ``time_sec`` (nothing dropped)."""
        return period_number_at(self._scenarios[0], time_sec, self._lead_sec)

    def stable_defended_side(
        self, time_sec: float, orientation: MatchOrientation
    ) -> GoalSide | None:
        """The defended side at ``time_sec`` if no scenario can change it, else ``None``."""
        sides = set()
        for periods in self._scenarios:
            period = period_number_at(periods, time_sec, self._lead_sec)
            sides.add(orientation.defended_side(period) if period is not None else None)
            if len(sides) > 1:
                return None
        return sides.pop()
