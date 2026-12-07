"""Goal back-tracking (#182): one clip per verified goal asks which tracked-team action caused it.

Pass 1 missed or mislabelled every action that led to a v3 goal, so the deterministic
``isLeadToGoal`` linker (#178) had nothing to link. After event verification and the
goal-stoppage cross-check, every surviving goal gets one clip covering ``t - pre .. t + post``
(10 s / 1 s in water polo). The answer must be one of the goal's eligible causes (the #178 cause
definitions of the goal's polarity) with a time inside the clip and before the goal:

* an existing candidate with that definition within :data:`CONFIRM_TOLERANCE_SEC` of the
  answered time is confirmed (left untouched, recorded as ``confirmed``);
* otherwise a new tracked-team candidate is created at that time, flagged
  ``GOAL_CAUSE_BACKTRACKED`` for review.

An answer may also locate the acting tracked player (#213): its sanitized ``actor_bbox_normalized``
and in-clip ``actor_time_sec`` become the created candidate's Pass 2 spatial hint, and fill the box
of a confirmed candidate that has none. A malformed box is discarded.

The linker then decides as usual; back-tracking never sets ``isLeadToGoal`` itself. Answers with a
code outside the eligible list, a time outside the clip or not before the goal are rejected;
low-confidence and missing answers change nothing.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field

from video_analyzer.pass1.models import ACTING_TEAM_TRACKED, Pass1EventCandidate
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import ClipWindow, SportProfile
from video_analyzer.verifier.apply import verifier_actor_hint
from video_analyzer.verifier.models import (
    GOAL_CAUSE_BACKTRACKED_REASON,
    LOW_VERIFIER_CONFIDENCE_THRESHOLD,
    GoalCauseOutcome,
    GoalCauseStatus,
    GoalCauseVerdict,
)

CONFIRM_TOLERANCE_SEC: float = 2.0
"""An existing candidate this close to the answered time is the same action."""

_TIME_DECIMALS: int = 3


@dataclass(frozen=True, slots=True)
class GoalBacktrackRequest:
    """One back-tracking clip: a verified goal and the causes it may have."""

    item_id: int
    goal: Pass1EventCandidate
    window: ClipWindow
    eligible: tuple[EventDefinition, ...]
    # Time of the previous goal of the same period: the #178 linker never links a cause at or
    # before it, so no such candidate is confirmed (``None``: no earlier goal).
    previous_goal_sec: float | None = None
    # Profile visual criteria of the eligible causes that have some (#213), in eligible order.
    cause_guidance: tuple[tuple[EventDefinition, str], ...] = ()

    @property
    def goal_time_sec(self) -> float:
        return self.goal.video_time_sec

    @property
    def clip_start_sec(self) -> float:
        return max(0.0, self.goal_time_sec - self.window.pre_sec)

    @property
    def clip_end_sec(self) -> float:
        return self.goal_time_sec + self.window.post_sec


@dataclass(slots=True)
class GoalBacktrackResponse:
    """Answers of the back-tracking clips plus their accounting (empty: nothing was asked)."""

    verdicts: dict[int, GoalCauseVerdict] = field(default_factory=dict)
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class GoalBacktrackResult:
    """Events with the created causes inserted in time order, plus one outcome per clip."""

    events: list[Pass1EventCandidate]
    created: list[Pass1EventCandidate] = field(default_factory=list)
    outcomes: list[GoalCauseOutcome] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def eligible_causes(
    profile: SportProfile, catalog: Sequence[EventDefinition], goal: EventDefinition
) -> tuple[EventDefinition, ...]:
    """The #178 cause definitions that can lead to ``goal`` (same polarity, never a goal)."""
    windows = profile.lead_to_goal_windows
    return tuple(
        definition
        for definition in catalog
        if definition.event_definition_id in windows
        and definition.event_definition_id not in profile.goal_event_ids
        and definition.is_positive == goal.is_positive
    )


def build_backtrack_requests(
    profile: SportProfile,
    catalog: Sequence[EventDefinition],
    events: Sequence[Pass1EventCandidate],
) -> list[GoalBacktrackRequest]:
    """One request per goal in ``events`` (time order); empty when the profile disables it."""
    window = profile.goal_backtrack_window
    if window is None:
        return []
    goals = sorted(
        (
            event
            for event in events
            if event.definition.event_definition_id in profile.goal_event_ids
        ),
        key=lambda event: event.video_time_sec,
    )
    requests: list[GoalBacktrackRequest] = []
    previous_by_period: dict[int, float] = {}
    for goal in goals:
        eligible = eligible_causes(profile, catalog, goal.definition)
        previous = previous_by_period.get(goal.period_number)
        previous_by_period[goal.period_number] = goal.video_time_sec
        if eligible:
            requests.append(
                GoalBacktrackRequest(
                    len(requests) + 1,
                    goal,
                    window,
                    eligible,
                    previous,
                    _cause_guidance(profile, eligible),
                )
            )
    return requests


def _cause_guidance(
    profile: SportProfile, eligible: Sequence[EventDefinition]
) -> tuple[tuple[EventDefinition, str], ...]:
    """The profile's visual criteria of the eligible causes that have some (#213)."""
    pairs = (
        (definition, profile.goal_cause_guidance(definition.event_definition_id))
        for definition in eligible
    )
    return tuple((definition, text) for definition, text in pairs if text)


def count_backtrack_goals(profile: SportProfile, events: Sequence[Pass1EventCandidate]) -> int:
    """Upper bound of back-tracking clips for ``events`` (every goal role event)."""
    if profile.goal_backtrack_window is None:
        return 0
    return sum(
        1 for event in events if event.definition.event_definition_id in profile.goal_event_ids
    )


def apply_goal_causes(
    requests: Sequence[GoalBacktrackRequest],
    verdicts: Mapping[int, GoalCauseVerdict],
    events: Sequence[Pass1EventCandidate],
    profile: SportProfile,
    tracked_cap_color_hint: str | None = None,
) -> GoalBacktrackResult:
    """Confirm or create the cause of every goal (``events`` objects are never removed)."""
    result = GoalBacktrackResult(events=list(events))
    for request in requests:
        outcome = _settle(request, verdicts.get(request.item_id), result)
        if outcome.status == GoalCauseStatus.CREATED:
            _insert_created(result, request, outcome, profile, tracked_cap_color_hint)
        if outcome.status == GoalCauseStatus.REJECTED:
            result.warnings.append(
                f"Goal back-tracking ignored the answer for the goal at "
                f"{request.goal_time_sec}s: {outcome.detail}."
            )
        result.outcomes.append(outcome)
    return result


def _settle(
    request: GoalBacktrackRequest,
    verdict: GoalCauseVerdict | None,
    result: GoalBacktrackResult,
) -> GoalCauseOutcome:
    """Decide what one answer does; a ``CREATED`` outcome is applied by the caller."""
    outcome = GoalCauseOutcome(
        item_id=request.item_id,
        goal_video_time_sec=request.goal_time_sec,
        goal_event_definition_id=request.goal.definition.event_definition_id,
        clip_start_sec=round(request.clip_start_sec, _TIME_DECIMALS),
        clip_end_sec=round(request.clip_end_sec, _TIME_DECIMALS),
        status=GoalCauseStatus.MISSING,
        goal_object_id=id(request.goal),
    )
    if verdict is None:
        return outcome
    outcome.confidence = verdict.confidence
    outcome.detail = verdict.reason
    outcome.cause_prompt_code = verdict.cause_prompt_code
    if verdict.cause_prompt_code is None:
        outcome.status = GoalCauseStatus.NO_CAUSE
        return outcome
    cause = _validated_cause(request, verdict)
    if isinstance(cause, str):
        outcome.status = GoalCauseStatus.REJECTED
        outcome.detail = cause
        return outcome
    definition, time_sec = cause
    outcome.cause_event_definition_id = definition.event_definition_id
    outcome.cause_video_time_sec = time_sec
    hint = _actor_hint(request, verdict)
    outcome.actor_bbox_normalized = hint.bbox
    outcome.actor_time_sec = hint.outcome_time(time_sec)
    if verdict.confidence < LOW_VERIFIER_CONFIDENCE_THRESHOLD:
        outcome.status = GoalCauseStatus.LOW_CONFIDENCE
        return outcome
    match = _matching_event(result.events, definition, time_sec, request)
    if match is not None:
        outcome.status = GoalCauseStatus.CONFIRMED
        outcome.cause_object_id = id(match)
        _backfill_actor_hint(match, hint.bbox, outcome.actor_time_sec)
        return outcome
    outcome.status = GoalCauseStatus.CREATED
    return outcome


@dataclass(frozen=True, slots=True)
class _ActorHint:
    """A back-tracking answer's sanitized actor box (#213).

    ``clip_time_sec`` is the absolute video time of the answer's ``actor_time_sec`` when it lies
    inside the clip, else ``None``.
    """

    bbox: list[float] | None = None
    clip_time_sec: float | None = None

    def outcome_time(self, cause_time_sec: float) -> float | None:
        """Time the box was localized at: the answered time, else the cause time (box only)."""
        if self.bbox is None:
            return None
        return cause_time_sec if self.clip_time_sec is None else self.clip_time_sec


def _actor_hint(request: GoalBacktrackRequest, verdict: GoalCauseVerdict) -> _ActorHint:
    """The answer's valid actor box and in-clip time; a malformed box is discarded."""
    bbox, clip_time = verifier_actor_hint(verdict, request.clip_start_sec, request.clip_end_sec)
    return _ActorHint(bbox, clip_time)


def _backfill_actor_hint(
    candidate: Pass1EventCandidate, bbox: list[float] | None, time_sec: float | None
) -> None:
    """Give a confirmed cause without a Pass 1 box the answer's box (never replace one).

    ``time_sec`` is the resolved localization time (:meth:`_ActorHint.outcome_time`): the
    answered in-clip time, else the cause time, as for a created cause.
    """
    if candidate.actor_bbox_normalized is not None or bbox is None:
        return
    candidate.actor_bbox_normalized = list(bbox)
    candidate.actor_time_sec = time_sec


def _validated_cause(
    request: GoalBacktrackRequest, verdict: GoalCauseVerdict
) -> tuple[EventDefinition, float] | str:
    """The answered definition and absolute time, or why the answer is rejected."""
    by_code = {item.prompt_code: item for item in request.eligible}
    definition = by_code.get(verdict.cause_prompt_code or "")
    if definition is None:
        return f"cause `{verdict.cause_prompt_code}` is not an eligible cause of this goal"
    if verdict.cause_offset_sec is None:
        return "the cause has no time"
    time_sec = round(request.clip_start_sec + verdict.cause_offset_sec, _TIME_DECIMALS)
    if time_sec >= request.goal_time_sec:
        return f"the cause at {time_sec}s is not before the goal"
    if request.previous_goal_sec is not None and time_sec <= request.previous_goal_sec:
        # The #178 linker never links a cause at or before the previous goal of the period.
        return f"the cause at {time_sec}s is not after the previous goal"
    return definition, time_sec


def _matching_event(
    events: Sequence[Pass1EventCandidate],
    definition: EventDefinition,
    time_sec: float,
    request: GoalBacktrackRequest,
) -> Pass1EventCandidate | None:
    """The closest candidate with ``definition`` near ``time_sec`` that the linker can accept.

    It has the goal's period and lies before the goal, strictly after the previous goal of
    that period. Periods are still Pass 1 labels here (segmentation runs later), as for the
    previous goal in :func:`build_backtrack_requests`.
    """
    floor_sec = -math.inf if request.previous_goal_sec is None else request.previous_goal_sec
    matches = [
        event
        for event in events
        if event.definition.event_definition_id == definition.event_definition_id
        and event.period_number == request.goal.period_number
        and floor_sec < event.video_time_sec < request.goal_time_sec
        and abs(event.video_time_sec - time_sec) <= CONFIRM_TOLERANCE_SEC
    ]
    return min(matches, key=lambda event: abs(event.video_time_sec - time_sec), default=None)


def _insert_created(
    result: GoalBacktrackResult,
    request: GoalBacktrackRequest,
    outcome: GoalCauseOutcome,
    profile: SportProfile,
    tracked_cap_color_hint: str | None,
) -> None:
    definition = next(
        item
        for item in request.eligible
        if item.event_definition_id == outcome.cause_event_definition_id
    )
    assert outcome.cause_video_time_sec is not None
    assert outcome.confidence is not None
    goal = request.goal
    candidate = Pass1EventCandidate(
        video_time_sec=outcome.cause_video_time_sec,
        definition=definition,
        period_number=goal.period_number,
        actor_bbox_normalized=(
            None if outcome.actor_bbox_normalized is None else list(outcome.actor_bbox_normalized)
        ),
        actor_time_sec=outcome.actor_time_sec,
        pool_zone_hint=None,
        cap_color_hint=profile.expected_actor_cap_color(
            definition.event_definition_id, tracked_cap_color_hint
        ),
        confidence=round(outcome.confidence, 4),
        evidence=(
            f"Goal back-tracking for the goal at {goal.video_time_sec}s: "
            f"{outcome.detail or 'cause identified'}"
        ),
        needs_review=True,
        review_reasons=[GOAL_CAUSE_BACKTRACKED_REASON],
        acting_team=ACTING_TEAM_TRACKED,
        tracked_attack_direction=goal.tracked_attack_direction,
        orientation_defended_side=goal.orientation_defended_side,
        orientation_period_number=goal.orientation_period_number,
    )
    # Before the first later event: the existing order is kept and the cause is never moved
    # past an event it precedes.
    position = next(
        (
            index
            for index, event in enumerate(result.events)
            if event.video_time_sec > candidate.video_time_sec
        ),
        len(result.events),
    )
    result.events.insert(position, candidate)
    result.created.append(candidate)
    outcome.cause_object_id = id(candidate)
