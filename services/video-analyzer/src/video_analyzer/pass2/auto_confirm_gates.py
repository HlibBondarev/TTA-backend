"""Deterministic signals behind the Pass 2 auto-confirm gates of #179, #207 and #235.

Spatial actor matching cannot tell teammates apart reliably on shots, on events that overlap
another verified event, on events whose goal contradicts the match orientation, or on events
whose actor never has the ball. These helpers compute those signals without any model call so
that the pipeline and the offline ``replay-actor-gates`` command share exactly one
implementation.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from video_analyzer.pass1.models import UNVERIFIED_REASON, Pass1EventCandidate
from video_analyzer.sport.profile import SportProfile

CONFLICT_WINDOW_SEC: float = 1.0
"""Two verified events closer than this (inclusive) both go to review."""

SIMULATED_MIN_ACTOR_MARGIN: float = 0.035
"""Runner-up margin simulated on v3 for the optional ``LOW_ACTOR_MARGIN`` gate (default off)."""

_SCORE_DECIMALS = 4
# Absorbs float subtraction error (about 1e-15 s). It also admits real gaps up to
# window + 1e-6 s, which is accepted: Pass 1 timestamps carry at most millisecond precision.
_BOUNDARY_TOLERANCE_SEC = 1e-6
_SIDES = ("left", "right")


def conflicting_event_indices(
    times_sec: Sequence[float], window_sec: float = CONFLICT_WINDOW_SEC
) -> frozenset[int]:
    """Return the 0-based indices of events with another event within ``window_sec``.

    The input order does not matter: events are compared chronologically and every member of
    a close pair is returned, so both events of a conflict go to review. Gaps are compared
    with a 1 microsecond tolerance, so an exact 1.0 s gap such as ``8.3 - 7.3`` stays inside the
    inclusive window despite floating-point error, while 1.0004 s or 1.001 s gaps stay outside.
    """
    limit_sec = window_sec + _BOUNDARY_TOLERANCE_SEC
    order = sorted(range(len(times_sec)), key=lambda index: times_sec[index])
    conflicts: set[int] = set()
    for earlier, later in zip(order, order[1:], strict=False):
        if times_sec[later] - times_sec[earlier] <= limit_sec:
            conflicts.update((earlier, later))
    return frozenset(conflicts)


def verified_conflict_indices(events: Sequence[Pass1EventCandidate]) -> frozenset[int]:
    """Return the 0-based indices of verified events with another verified event nearby.

    Events the verifier left ``UNVERIFIED`` (skipped by the budget or failed open) neither
    conflict nor cause a conflict; the result indexes the original ``events`` sequence.
    """
    verified = [
        index for index, event in enumerate(events) if UNVERIFIED_REASON not in event.review_reasons
    ]
    times = [events[index].video_time_sec for index in verified]
    return frozenset(verified[position] for position in conflicting_event_indices(times))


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
    goalkeeper side gate, and events without a side rule, an observed goal side, or a resolved
    orientation never block.
    """
    event_id = candidate.definition.event_definition_id
    if profile.is_goalkeeper_event(event_id):
        return False
    rule = profile.goal_side_rules.get(event_id)
    defended = candidate.orientation_defended_side
    observed = candidate.observed_goal_side()
    if rule is None or defended is None or observed is None:
        return False
    attacked = _SIDES[1] if defended == _SIDES[0] else _SIDES[0]
    expected = defended if rule.expected_goal == "defended" else attacked
    return observed != expected


def ball_evidence_missing(
    candidate: Pass1EventCandidate, profile: SportProfile, has_ball_evidence: bool | None
) -> bool | None:
    """Whether a ball-action event lacks ball evidence on its chosen tracklet (#207).

    A possession event is performed by the player holding or releasing the ball. Its actor is
    trusted for auto-confirmation only when the chosen tracklet was near the ball (single-frame
    ball bonus) or held it (#183 carrier vote).

    Returns:
        ``None`` when the gate does not apply: the event is not a ball action, or the ball
        evidence of the tracklet is unknown (an older debug record). Otherwise ``True`` when the
        evidence is missing.
    """
    if has_ball_evidence is None:
        return None
    if not profile.is_ball_action_event(candidate.definition.event_definition_id):
        return None
    return not has_ball_evidence


def non_possession_actor_ambiguous(candidate: Pass1EventCandidate, profile: SportProfile) -> bool:
    """True when the event's actor neither holds nor wins the ball (#235).

    Unlike :func:`ball_evidence_missing`, the decision depends on the event only: missing ball
    evidence is expected here, and a ball near the chosen tracklet would not confirm it either.
    Goalkeeper-role events are attributed from the goalkeeper role and never block.
    """
    event_id = candidate.definition.event_definition_id
    if profile.is_goalkeeper_event(event_id):
        return False
    return profile.is_non_possession_actor_event(event_id)


def low_actor_margin(margin: float | None, min_margin: float | None) -> bool:
    """True when the optional margin gate is enabled and the runner-up is too close."""
    if min_margin is None or margin is None:
        return False
    return margin < min_margin
