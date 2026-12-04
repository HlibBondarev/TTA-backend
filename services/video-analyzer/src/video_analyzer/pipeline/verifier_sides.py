"""Resolved sides the event verifier may be told once the anchors are verified (#176, #181).

Anchors are verified before events (#181), so every ``PeriodStart`` the verifier dropped or
re-timed is already settled when the events are judged. The periods of the events are then
placed by the real :class:`PeriodSegmenter` on the verified anchors. Event verification can still
drop events, and the segmenter uses events as boundary evidence, so an event's side is only handed
to the verifier when it is the same with and without the candidate events as evidence. A scenario
that leaves no period boundary at all is skipped: segmentation then emits no periods and keeps the
raw Gemini labels, so there is no period structure a side could be checked against.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from video_analyzer.pass1.models import GoalSide, Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import (
    PeriodRules,
    PeriodSegmenter,
    SegmentedPeriod,
    period_number_at,
)
from video_analyzer.pipeline.orientation import MatchOrientation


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
    """Period placements of every scenario event verification could still produce."""

    def __init__(
        self, scenarios: Sequence[Sequence[SegmentedPeriod]], lead_sec: float = 0.0
    ) -> None:
        if not scenarios:
            raise ValueError("at least the baseline scenario is required.")
        self._scenarios = [list(periods) for periods in scenarios]
        self._lead_sec = lead_sec

    @classmethod
    def after_anchor_verification(
        cls,
        anchors: Sequence[Pass1AnchorCandidate],
        events: Sequence[Pass1EventCandidate],
        rules: PeriodRules,
        duration_sec: float,
    ) -> VerifierSides:
        """Segment the verified ``anchors`` with and without ``events`` as boundary evidence.

        The first scenario keeps every event (the provisional baseline).
        """
        scenarios: list[list[SegmentedPeriod]] = []
        for evidence in (events, ()):
            periods = _segment(anchors, evidence, rules, duration_sec)
            if periods or not scenarios:
                scenarios.append(periods)
        return cls(scenarios, rules.period_start_lead_sec)

    @property
    def scenario_count(self) -> int:
        return len(self._scenarios)

    def period_at(self, time_sec: float) -> int | None:
        """Provisional period of ``time_sec`` (every event kept)."""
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
