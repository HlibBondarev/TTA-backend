"""Post-segmentation anchor refinement shared by the pipeline and the offline replay.

Runs on the chronologically segmented anchors (final period numbers):

1. :func:`enforce_stoppage_plausibility` drops implausibly short stoppage pairs and flags pairs
   whose end may be early, so a fake stoppage cannot block the next step.
2. :func:`resolve_first_touch_starts` moves every ``PeriodStart`` from the sprint whistle to the
   first ball touch.

Neither step can leave a period without active play time: dropping a stoppage pair only adds
active time, and a ``PeriodStart`` never moves to or past the next anchor of its period.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_start_resolver import (
    FirstTouchResolution,
    FirstTouchRules,
    resolve_first_touch_starts,
)
from video_analyzer.pass1.stoppage_plausibility import (
    StoppagePlausibilityResult,
    StoppageRules,
    enforce_stoppage_plausibility,
)
from video_analyzer.sport.profile import SportProfile


@dataclass(slots=True)
class AnchorRefinement:
    """Refined anchors and the decisions of both steps."""

    anchors: list[Pass1AnchorCandidate]
    plausibility: StoppagePlausibilityResult
    first_touch: FirstTouchResolution
    warnings: list[str] = field(default_factory=list)


def refine_segmented_anchors(
    anchors: Sequence[Pass1AnchorCandidate],
    events: Sequence[Pass1EventCandidate],
    profile: SportProfile,
) -> AnchorRefinement:
    """Apply stoppage plausibility, then first-touch period starts, to segmented anchors."""
    plausibility = enforce_stoppage_plausibility(anchors, StoppageRules.for_profile(profile))
    first_touch = resolve_first_touch_starts(
        plausibility.anchors, events, FirstTouchRules.for_profile(profile)
    )
    return AnchorRefinement(
        anchors=first_touch.anchors,
        plausibility=plausibility,
        first_touch=first_touch,
        warnings=[*plausibility.warnings, *first_touch.warnings],
    )
