"""Offline replay of the post-segmentation anchor refinement on a draft (no API calls).

The replay rebuilds anchors and events from a draft whose ``periodNumber`` values are already
chronological (e.g. after ``replay-periods``), applies :func:`refine_segmented_anchors` exactly
as the pipeline does (stoppage plausibility, then first-touch ``PeriodStart``), and returns the
refined draft copy, ready for the ``evaluate`` command. With a full-match ground truth the summary
also reports the ``PeriodStart`` error against the labelled first ball touch.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from video_analyzer.eval.period_replay import (
    anchor_payload,
    draft_anchor_candidates,
    draft_event_candidate,
    validate_draft,
)
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass1.period_segmenter import clean_active_seconds
from video_analyzer.pass1.period_start_resolver import FirstTouchDecision
from video_analyzer.pipeline.anchor_refinement import AnchorRefinement, refine_segmented_anchors
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import SportProfile


@dataclass(frozen=True, slots=True)
class PeriodStartReplay:
    """One ``PeriodStart`` before and after the first-touch resolver."""

    period_number: int
    before_sec: float
    after_sec: float
    source: str
    first_touch_sec: float | None = None

    @property
    def before_error_sec(self) -> float | None:
        return _error(self.before_sec, self.first_touch_sec)

    @property
    def after_error_sec(self) -> float | None:
        return _error(self.after_sec, self.first_touch_sec)

    def to_dict(self) -> dict[str, Any]:
        return {
            "periodNumber": self.period_number,
            "beforeSec": self.before_sec,
            "afterSec": self.after_sec,
            "source": self.source,
            "firstTouchSec": self.first_touch_sec,
            "beforeErrorSec": self.before_error_sec,
            "afterErrorSec": self.after_error_sec,
        }


@dataclass(slots=True)
class AnchorReplay:
    """Replay outcome: the refined draft payload plus a summary report."""

    draft: dict[str, Any]
    period_starts: list[PeriodStartReplay] = field(default_factory=list)
    dropped_stoppages: list[tuple[float, float]] = field(default_factory=list)
    flagged_stoppages: list[tuple[float, float]] = field(default_factory=list)
    active_sec_by_period: dict[int, float] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def mean_abs_error(self, *, after: bool) -> float | None:
        """Mean absolute ``PeriodStart`` error against the labelled first touches."""
        errors = [
            item.after_error_sec if after else item.before_error_sec for item in self.period_starts
        ]
        known = [abs(error) for error in errors if error is not None]
        return round(sum(known) / len(known), 3) if known else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "periodStartMaeBeforeSec": self.mean_abs_error(after=False),
            "periodStartMaeAfterSec": self.mean_abs_error(after=True),
            "periodStarts": [item.to_dict() for item in self.period_starts],
            "droppedStoppages": [list(pair) for pair in self.dropped_stoppages],
            "flaggedStoppages": [list(pair) for pair in self.flagged_stoppages],
            "activeSecByPeriod": {
                str(k): round(v, 3) for k, v in self.active_sec_by_period.items()
            },
            "warnings": list(self.warnings),
        }


def replay_anchor_refinement(
    draft: dict[str, Any],
    profile: SportProfile,
    truth: FullMatchGroundTruth | None = None,
) -> AnchorReplay:
    """Refine the anchors of a copy of ``draft`` (left unchanged).

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    anchors = draft_anchor_candidates(replayed)
    events = [draft_event_candidate(item) for item in replayed.get("events", [])]
    before = {id(anchor): anchor.video_time_sec for anchor in anchors}
    refinement = refine_segmented_anchors(anchors, events, profile)
    replayed["timeAnchors"] = [anchor_payload(anchor) for anchor in refinement.anchors]
    return AnchorReplay(
        draft=replayed,
        period_starts=_period_starts(refinement, before, _first_touches(truth)),
        dropped_stoppages=_pairs(refinement.plausibility.dropped),
        flagged_stoppages=[
            (_pair_start(end, refinement.anchors), end.video_time_sec)
            for end in refinement.plausibility.flagged
        ],
        active_sec_by_period=_active_seconds(refinement.anchors),
        warnings=list(refinement.warnings),
    )


def _first_touches(truth: FullMatchGroundTruth | None) -> dict[int, float]:
    if truth is None:
        return {}
    return {period.period_number: period.clock_start_first_touch_sec for period in truth.periods}


def _period_starts(
    refinement: AnchorRefinement, before: dict[int, float], touches: dict[int, float]
) -> list[PeriodStartReplay]:
    decisions = {item.period_number: item for item in refinement.first_touch.decisions}
    starts = [a for a in refinement.anchors if a.type == TimeAnchorType.PERIOD_START]
    return [
        PeriodStartReplay(
            period_number=start.period_number,
            before_sec=before.get(id(start), start.video_time_sec),
            after_sec=start.video_time_sec,
            source=_source(decisions.get(start.period_number)),
            first_touch_sec=touches.get(start.period_number),
        )
        for start in sorted(starts, key=lambda a: a.video_time_sec)
    ]


def _source(decision: FirstTouchDecision | None) -> str:
    return decision.source if decision is not None else "unchanged"


def _pairs(dropped: list[Pass1AnchorCandidate]) -> list[tuple[float, float]]:
    times = [anchor.video_time_sec for anchor in dropped]
    return list(zip(times[0::2], times[1::2], strict=True))


def _pair_start(end: Pass1AnchorCandidate, anchors: list[Pass1AnchorCandidate]) -> float:
    """Time of the ``StoppageStart`` directly before a flagged ``StoppageEnd``."""
    return max(
        anchor.video_time_sec
        for anchor in anchors
        if anchor.type == TimeAnchorType.STOPPAGE_START
        and anchor.period_number == end.period_number
        and anchor.video_time_sec < end.video_time_sec
    )


def _active_seconds(anchors: list[Pass1AnchorCandidate]) -> dict[int, float]:
    numbers = sorted({anchor.period_number for anchor in anchors})
    return {
        number: clean_active_seconds(a for a in anchors if a.period_number == number)
        for number in numbers
    }


def _error(time_sec: float, reference: float | None) -> float | None:
    return None if reference is None else round(time_sec - reference, 3)
