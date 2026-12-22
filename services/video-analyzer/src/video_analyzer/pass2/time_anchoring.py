"""Ball-release time anchoring of a Pass 2 event, run before actor matching (#205).

Pass 1 times shots and goals 1.5-2.0 s late, at the impact, rebound or save. This stage looks for
the ball release inside the event's role window, using only the kept ball detections and the
Pass 1 hint, and returns the time every later Pass 2 step centres on:

* the single-frame matcher's nearest frame and time penalty,
* its ball sub-window, and
* the crop selection window.

It is controlled by ``Settings.pass2_time_anchoring`` and is independent of the #183 re-ranking
(``Settings.pass2_refined_actor_matching``). Without a detectable release, every step stays on
the Pass 1 time. The search itself is :func:`~video_analyzer.pass2.refined_matching.\
refine_event_time`, so live anchoring and the offline replay share one implementation.
"""

from __future__ import annotations

from collections.abc import Sequence

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.refined_matching import (
    EventHint,
    FrameEvidence,
    TimeRefinement,
    kept_ball_samples,
    refine_event_time,
)
from video_analyzer.pass2.tracker import FrameDetection
from video_analyzer.sport.profile import Pass2Window, SportProfile


def event_hint(
    candidate: Pass1EventCandidate,
    profile: SportProfile,
    window: Pass2Window | None,
    *,
    actor_time_sec: float | None = None,
) -> EventHint:
    """What Pass 1 said about ``candidate``, with the event's Pass 2 role window.

    Args:
        candidate: Pass 1 event candidate.
        profile: Sport profile that knows the goalkeeper, possession and shot-action events.
        window: Role window of the event; ``None`` when the caller did not resolve one.
        actor_time_sec: Time the actor box was localized at, already checked to lie in the
            Pass 2 window (#213); ``None``: the box applies at the anchored time.
    """
    definition_id = candidate.definition.event_definition_id
    return EventHint(
        event_time_sec=candidate.video_time_sec,
        pass1_confidence=candidate.confidence,
        target_bbox_normalized=_normalized_box(candidate.actor_bbox_normalized),
        is_shot=candidate.definition.is_shot or profile.is_shot_action_event(definition_id),
        is_ball_action=profile.is_ball_action_event(definition_id),
        is_goalkeeper_event=profile.is_goalkeeper_event(definition_id),
        window=window,
        actor_time_sec=actor_time_sec,
    )


def anchor_event_time(
    hint: EventHint,
    ball_detections: Sequence[FrameDetection],
    frame_width: int,
    frame_height: int,
    *,
    enabled: bool = True,
) -> TimeRefinement:
    """Return the ball-release time of the event, or its Pass 1 time.

    Args:
        hint: Pass 1 hint with the role window to search.
        ball_detections: Ball detections of the Pass 2 window; rejected ones are ignored.
        frame_width: Native frame width in pixels (speeds are measured in frame diagonals).
        frame_height: Native frame height in pixels.
        enabled: ``False`` keeps the Pass 1 time (``PASS2_TIME_ANCHORING=false``).

    Returns:
        :class:`TimeRefinement` with source ``BALL_RELEASE`` when a release was found, else
        ``PASS1``.
    """
    if not enabled or frame_width <= 0 or frame_height <= 0:
        return TimeRefinement.at_pass1(hint)
    evidence = FrameEvidence(
        hint, frame_width, frame_height, ball=kept_ball_samples(ball_detections)
    )
    return refine_event_time(evidence)


def _normalized_box(box: Sequence[float] | None) -> tuple[float, float, float, float] | None:
    if box is None or len(box) != 4:
        return None
    return float(box[0]), float(box[1]), float(box[2]), float(box[3])
