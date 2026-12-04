"""Moves every ``PeriodStart`` from the sprint whistle to the first ball touch.

Contract: ``PeriodStart.videoTimeSec`` (and therefore the persisted time anchor) is the first ball
touch, because the period clock starts there, about 7-8 s after the sprint whistle. Pass 1 times
the anchor from the whistle, so after chronological period segmentation every start is moved:

* to the earliest verified first-touch event (Sprint Won / Sprint Lost in water polo) inside
  ``[whistle, whistle + window]``; events before the whistle are ignored;
* otherwise to ``whistle + offset``, flagged ``PERIOD_START_FIRST_TOUCH_ESTIMATED`` for review.

The whistle time is kept in the anchor's ``evidence`` and in a warning. A start is never moved to
or past the next anchor of its period (that would remove all active play before it); it then
stays on the whistle, flagged ``PERIOD_START_FIRST_TOUCH_BLOCKED``. A start inferred by
segmentation is no whistle: it only moves onto a first-touch event, never by the estimate.
Events between the whistle and the first touch keep their period (the profile's period-start
lead covers them); the first-touch event itself sits exactly on the new start.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from video_analyzer.pass1.models import (
    UNVERIFIED_REASON,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import PERIOD_BOUNDARY_INFERRED
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile

PERIOD_START_FIRST_TOUCH: str = "PERIOD_START_FIRST_TOUCH"
PERIOD_START_FIRST_TOUCH_ESTIMATED: str = "PERIOD_START_FIRST_TOUCH_ESTIMATED"
PERIOD_START_FIRST_TOUCH_BLOCKED: str = "PERIOD_START_FIRST_TOUCH_BLOCKED"

_TIME_DECIMALS: int = 3

FirstTouchSource = Literal["event", "estimated", "blocked", "unchanged"]


@dataclass(frozen=True, slots=True)
class FirstTouchRules:
    """Where the first ball touch is searched after a period-start whistle.

    Attributes:
        touch_event_ids: Events marking the first touch (empty disables the resolver).
        window_sec: Seconds after the whistle searched for such an event.
        offset_sec: Estimated whistle-to-touch delay when no event is found (0: no estimate).
    """

    touch_event_ids: frozenset[EventDefinitionId] = frozenset()
    window_sec: float = 0.0
    offset_sec: float = 0.0

    @classmethod
    def for_profile(cls, profile: SportProfile) -> FirstTouchRules:
        """Read the first-touch settings of ``profile``."""
        return cls(
            touch_event_ids=profile.first_touch_event_ids,
            window_sec=profile.first_touch_window_sec,
            offset_sec=profile.first_touch_offset_sec,
        )

    @property
    def enabled(self) -> bool:
        return bool(self.touch_event_ids) and self.window_sec > 0.0


@dataclass(frozen=True, slots=True)
class FirstTouchDecision:
    """How one ``PeriodStart`` was timed."""

    period_number: int
    original_sec: float
    start_sec: float
    source: FirstTouchSource
    event_time_sec: float | None = None


@dataclass(slots=True)
class FirstTouchResolution:
    """The (mutated) anchors plus one decision per resolved ``PeriodStart``."""

    anchors: list[Pass1AnchorCandidate]
    decisions: list[FirstTouchDecision] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def resolve_first_touch_starts(
    anchors: Sequence[Pass1AnchorCandidate],
    events: Sequence[Pass1EventCandidate],
    rules: FirstTouchRules,
) -> FirstTouchResolution:
    """Re-time every ``PeriodStart`` of segmented ``anchors`` to the first ball touch.

    Args:
        anchors: Anchors after chronological period segmentation (mutated in place).
        events: Verified events after segmentation; unverified (fail-open) ones are ignored.
        rules: First-touch settings of the sport.

    Returns:
        The same anchors (input order) with the decisions and warnings.
    """
    resolution = FirstTouchResolution(anchors=list(anchors))
    if not rules.enabled:
        return resolution
    touches = sorted(
        (event for event in events if _is_touch(event, rules)), key=lambda e: e.video_time_sec
    )
    starts = [a for a in anchors if a.type == TimeAnchorType.PERIOD_START]
    for start in sorted(starts, key=lambda a: a.video_time_sec):
        if PERIOD_START_FIRST_TOUCH in (start.evidence or ""):
            continue  # Already resolved (for example a replayed draft).
        decision = _resolve(start, _next_anchor_sec(start, anchors), touches, rules)
        resolution.decisions.append(decision)
        warning = _apply(start, decision, touches)
        if warning:
            resolution.warnings.append(warning)
    return resolution


def _is_touch(event: Pass1EventCandidate, rules: FirstTouchRules) -> bool:
    return (
        event.definition.event_definition_id in rules.touch_event_ids
        and UNVERIFIED_REASON not in event.review_reasons
    )


def _next_anchor_sec(start: Pass1AnchorCandidate, anchors: Sequence[Pass1AnchorCandidate]) -> float:
    """Time of the next anchor of the start's period (infinity when there is none).

    An anchor at the start's own timestamp counts too, so the start never moves past it.
    """
    return min(
        (
            anchor.video_time_sec
            for anchor in anchors
            if anchor is not start
            and anchor.period_number == start.period_number
            and anchor.video_time_sec >= start.video_time_sec
        ),
        default=float("inf"),
    )


def _resolve(
    start: Pass1AnchorCandidate,
    limit_sec: float,
    touches: Sequence[Pass1EventCandidate],
    rules: FirstTouchRules,
) -> FirstTouchDecision:
    original = start.video_time_sec
    touch = next(
        (
            event.video_time_sec
            for event in touches
            if original <= event.video_time_sec <= original + rules.window_sec
        ),
        None,
    )
    if touch is not None and touch < limit_sec:
        return FirstTouchDecision(start.period_number, original, touch, "event", touch)
    if _was_inferred(start) or rules.offset_sec <= 0.0:
        return FirstTouchDecision(start.period_number, original, original, "unchanged")
    estimate = round(original + rules.offset_sec, _TIME_DECIMALS)
    if estimate < limit_sec:
        return FirstTouchDecision(start.period_number, original, estimate, "estimated")
    return FirstTouchDecision(start.period_number, original, original, "blocked")


def _was_inferred(start: Pass1AnchorCandidate) -> bool:
    return (start.evidence or "").startswith(PERIOD_BOUNDARY_INFERRED)


def _apply(
    start: Pass1AnchorCandidate,
    decision: FirstTouchDecision,
    touches: Sequence[Pass1EventCandidate],
) -> str | None:
    """Re-time ``start`` according to ``decision``; returns the warning to report, if any."""
    original = decision.original_sec
    period = f"Period {decision.period_number}"
    if decision.source == "unchanged":
        return None
    start.video_time_sec = decision.start_sec
    if decision.source == "event":
        name = next(
            e.definition.name for e in touches if e.video_time_sec == decision.event_time_sec
        )
        origin = _origin(start, original)
        start.add_evidence_note(
            f"{PERIOD_START_FIRST_TOUCH}: first ball touch ({name}) at {decision.start_sec}s; "
            f"{origin}."
        )
        if decision.start_sec == original:
            return None
        return (
            f"{period}: moved PeriodStart from the {origin} to the first ball touch ({name}) "
            f"at {decision.start_sec}s."
        )
    start.needs_review = True
    if decision.source == "estimated":
        start.add_evidence_note(
            f"{PERIOD_START_FIRST_TOUCH_ESTIMATED}: no first-touch event found; estimated "
            f"{round(decision.start_sec - original, _TIME_DECIMALS)}s after the sprint whistle "
            f"at {original}s."
        )
        return (
            f"{PERIOD_START_FIRST_TOUCH_ESTIMATED}: {period} PeriodStart moved from the sprint "
            f"whistle at {original}s to the estimated first ball touch at {decision.start_sec}s; "
            "flagged for review."
        )
    start.add_evidence_note(
        f"{PERIOD_START_FIRST_TOUCH_BLOCKED}: kept on the sprint whistle at {original}s because "
        "the next anchor leaves no room for the first ball touch."
    )
    return (
        f"{PERIOD_START_FIRST_TOUCH_BLOCKED}: {period} PeriodStart kept on the sprint whistle at "
        f"{original}s (the next anchor precedes the first ball touch); flagged for review."
    )


def _origin(start: Pass1AnchorCandidate, original_sec: float) -> str:
    if _was_inferred(start):
        return f"inferred period start at {original_sec}s"
    return f"sprint whistle at {original_sec}s"
