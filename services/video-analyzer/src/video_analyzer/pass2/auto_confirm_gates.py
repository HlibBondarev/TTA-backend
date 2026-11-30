"""Deterministic signals behind the Pass 2 auto-confirm gates of #179.

Spatial actor matching cannot tell teammates apart reliably on shots, on events that overlap
another verified event, or on events whose goal contradicts the match orientation. These
helpers compute those signals without any model call so that the pipeline and the offline
``replay-actor-gates`` command share exactly one implementation.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.sport.profile import SportProfile, zone_side

CONFLICT_WINDOW_SEC: float = 1.0
"""Two verified events closer than this (inclusive) both go to review."""

SIMULATED_MIN_ACTOR_MARGIN: float = 0.035
"""Runner-up margin simulated on v3 for the optional ``LOW_ACTOR_MARGIN`` gate (default off)."""

_SCORE_DECIMALS = 4
_SIDES = ("left", "right")


def conflicting_event_indices(
    times_sec: Sequence[float], window_sec: float = CONFLICT_WINDOW_SEC
) -> frozenset[int]:
    """Return the 0-based indices of events with another event within ``window_sec``.

    The input order does not matter: events are compared chronologically and every member of
    a close pair is returned, so both events of a conflict go to review.
    """
    order = sorted(range(len(times_sec)), key=lambda index: times_sec[index])
    conflicts: set[int] = set()
    for earlier, later in zip(order, order[1:], strict=False):
        if times_sec[later] - times_sec[earlier] <= window_sec:
            conflicts.update((earlier, later))
    return frozenset(conflicts)


def runner_up_margin(scores: Iterable[float]) -> float | None:
    """Gap between the best and the second-best actor score (``None`` without a runner-up)."""
    ranked = sorted(scores, reverse=True)
    if len(ranked) < 2:
        return None
    return round(ranked[0] - ranked[1], _SCORE_DECIMALS)


def goal_side_inconsistent(candidate: Pass1EventCandidate, profile: SportProfile) -> bool:
    """True when the event's absolute goal contradicts the resolved match orientation.

    Only the match-level orientation (``orientation_defended_side``) is used; the noisy
    per-chunk Pass 1 direction never decides. Goalkeeper-role events are left to the
    goalkeeper side gate, and events without a side rule, an absolute zone, or a resolved
    orientation never block.
    """
    event_id = candidate.definition.event_definition_id
    if profile.is_goalkeeper_event(event_id):
        return False
    rule = profile.goal_side_rules.get(event_id)
    defended = candidate.orientation_defended_side
    observed = zone_side(candidate.pool_zone_hint)
    if rule is None or defended is None or observed is None:
        return False
    attacked = _SIDES[1] if defended == _SIDES[0] else _SIDES[0]
    expected = defended if rule.expected_goal == "defended" else attacked
    return observed != expected


def low_actor_margin(margin: float | None, min_margin: float | None) -> bool:
    """True when the optional margin gate is enabled and the runner-up is too close."""
    if min_margin is None or margin is None:
        return False
    return margin < min_margin
