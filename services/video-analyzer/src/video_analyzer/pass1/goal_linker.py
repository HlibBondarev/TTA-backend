"""Deterministic ``isLeadToGoal`` links between goals and the tracked-team action behind them.

Runs on segmented, live, oriented events (after #175 period segmentation, #177 stoppage
plausibility, the dead-time filter and the polarity repair) and before Pass 2:

* A goal itself is never a cause: goal-role definitions are never linked.
* Each goal links to **at most one** cause: the nearest preceding event of the same period, after
  the previous goal of that period, whose definition can cause a goal of that polarity (a scored
  goal takes a positive definition, a conceded goal a negative one). Events of the opponent team
  are never causes.
* That nearest candidate is accepted only when it fits its class window, measured in active play
  time (stoppage intervals excluded); otherwise the goal gets no link at all, the search never
  continues further back.
* The goal's own stoppage is not an intervening stoppage: one that starts less than
  :data:`OWN_STOPPAGE_LEAD_SEC` before the goal, or at any time after it, is ignored.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from video_analyzer.pass1.dead_time_filter import build_stoppage_intervals
from video_analyzer.pass1.models import (
    ACTING_TEAM_OPPONENT,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import LeadToGoalWindow, SportProfile

# Ground truth has StoppageStart 1989.0 for the conceded goal at 1989.5: the referee whistle
# for a goal can precede the timestamp of the goal event itself.
OWN_STOPPAGE_LEAD_SEC: float = 1.0
_TIME_DECIMALS: int = 3
# Absorbs float subtraction noise only (e.g. 10.1 - 9.1 = 0.9999999999999996); boundary checks
# never round, so a 0.9996 s lead stays below 1.0 s and a 12.0004 s gap stays above 12 s.
_FLOAT_EPSILON_SEC: float = 1e-9

Interval = tuple[float, float]


class GoalLinkOutcome(StrEnum):
    """Why a goal did or did not get a cause."""

    LINKED = "linked"
    NO_CANDIDATE = "no_candidate"
    STOPPAGE_INTERVENED = "stoppage_intervened"
    OUTSIDE_WINDOW = "outside_window"


@dataclass(frozen=True, slots=True)
class GoalLinkRules:
    """Profile data driving the linker (empty rules link nothing)."""

    goal_event_ids: frozenset[EventDefinitionId] = frozenset()
    windows: Mapping[EventDefinitionId, LeadToGoalWindow] = field(default_factory=dict)
    own_stoppage_lead_sec: float = OWN_STOPPAGE_LEAD_SEC

    @classmethod
    def for_profile(cls, profile: SportProfile) -> GoalLinkRules:
        """Read the goal roles and cause windows of ``profile``."""
        return cls(goal_event_ids=profile.goal_event_ids, windows=profile.lead_to_goal_windows)


@dataclass(frozen=True, slots=True)
class GoalLinkDecision:
    """The linker's verdict for one goal; indices point into the linker's input events."""

    goal_index: int
    outcome: GoalLinkOutcome
    cause_index: int | None = None
    cause_class: str | None = None
    active_sec: float | None = None

    @property
    def linked(self) -> bool:
        return self.outcome == GoalLinkOutcome.LINKED


@dataclass(slots=True)
class GoalLinkResult:
    """One decision per goal, in goal time order."""

    decisions: list[GoalLinkDecision] = field(default_factory=list)

    @property
    def links(self) -> list[GoalLinkDecision]:
        return [decision for decision in self.decisions if decision.linked]

    def cause_indices(self) -> frozenset[int]:
        """Input indices of every event that leads to a goal."""
        return frozenset(d.cause_index for d in self.links if d.cause_index is not None)


def active_time_between(intervals: Sequence[Interval], t0: float, t1: float) -> float:
    """Wall time from ``t0`` to ``t1`` minus the parts covered by stoppage ``intervals``.

    Rounded to milliseconds for reporting; window checks use :func:`_raw_active_time`.
    """
    return round(_raw_active_time(intervals, t0, t1), _TIME_DECIMALS)


def _raw_active_time(intervals: Sequence[Interval], t0: float, t1: float) -> float:
    if t1 <= t0:
        return 0.0
    stopped = sum(_overlap(interval, t0, t1) for interval in _merged(intervals))
    return max(0.0, (t1 - t0) - stopped)


def link_goals(
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    rules: GoalLinkRules,
) -> GoalLinkResult:
    """Decide the ``isLeadToGoal`` cause of every goal in ``events`` (inputs are not mutated).

    Stoppages are the ``StoppageStart..StoppageEnd`` intervals of each period that survived
    verification and plausibility, exactly as the dead-time filter sees them.
    """
    intervals = build_stoppage_intervals(anchors, include_unverified_trailing=False)
    by_period: dict[int, list[int]] = defaultdict(list)
    for index, event in enumerate(events):
        by_period[event.period_number].append(index)
    decisions: list[GoalLinkDecision] = []
    for period in sorted(by_period):
        ordered = sorted(by_period[period], key=lambda i: (events[i].video_time_sec, i))
        decisions.extend(_link_period(events, ordered, intervals.get(period, []), rules))
    decisions.sort(key=lambda d: (events[d.goal_index].video_time_sec, d.goal_index))
    return GoalLinkResult(decisions=decisions)


def goal_of_cause(
    events: Sequence[Pass1EventCandidate],
    cause_index: int,
    goal_event_ids: frozenset[EventDefinitionId],
) -> int | None:
    """Index of the goal a linked cause leads to, from the event list alone (#207).

    A goal links to the nearest cause after the previous goal of its period, so the goal of a
    linked cause is the first goal of the same period after it. Pass 2 only receives the cause
    indices; this recovers each pair without the link decisions. ``None`` when no goal follows.
    """
    cause = events[cause_index]
    goals = [
        index
        for index, event in enumerate(events)
        if event.definition.event_definition_id in goal_event_ids
        and event.period_number == cause.period_number
        and event.video_time_sec > cause.video_time_sec
    ]
    return min(goals, key=lambda index: (events[index].video_time_sec, index), default=None)


def _link_period(
    events: Sequence[Pass1EventCandidate],
    ordered: list[int],
    intervals: list[Interval],
    rules: GoalLinkRules,
) -> list[GoalLinkDecision]:
    """Decide every goal of one period; ``ordered`` holds its event indices in time order."""
    decisions: list[GoalLinkDecision] = []
    previous_goal: Pass1EventCandidate | None = None
    for position, index in enumerate(ordered):
        goal = events[index]
        if goal.definition.event_definition_id not in rules.goal_event_ids:
            continue
        floor_sec = previous_goal.video_time_sec if previous_goal is not None else -math.inf
        cause = _nearest_cause(events, ordered[:position], goal, floor_sec, rules)
        decisions.append(_decide(events, index, cause, intervals, rules))
        previous_goal = goal
    return decisions


def _nearest_cause(
    events: Sequence[Pass1EventCandidate],
    preceding: list[int],
    goal: Pass1EventCandidate,
    floor_sec: float,
    rules: GoalLinkRules,
) -> int | None:
    """Nearest event in ``(floor_sec, goal)`` that can cause a goal of ``goal``'s polarity.

    The search stops at the previous goal: a cause never crosses an earlier goal.
    """
    for index in reversed(preceding):
        event = events[index]
        if event.video_time_sec <= floor_sec:
            return None
        if event.video_time_sec < goal.video_time_sec and _can_cause(event, goal, rules):
            return index
    return None


def _can_cause(event: Pass1EventCandidate, goal: Pass1EventCandidate, rules: GoalLinkRules) -> bool:
    definition = event.definition
    return (
        definition.event_definition_id in rules.windows
        and definition.event_definition_id not in rules.goal_event_ids
        and event.acting_team != ACTING_TEAM_OPPONENT
        and definition.is_positive == goal.definition.is_positive
    )


def _decide(
    events: Sequence[Pass1EventCandidate],
    goal_index: int,
    cause_index: int | None,
    intervals: list[Interval],
    rules: GoalLinkRules,
) -> GoalLinkDecision:
    if cause_index is None:
        return GoalLinkDecision(goal_index, GoalLinkOutcome.NO_CANDIDATE)
    goal_sec = events[goal_index].video_time_sec
    cause_sec = events[cause_index].video_time_sec
    window = rules.windows[events[cause_index].definition.event_definition_id]
    intervening = [
        interval
        for interval in intervals
        if goal_sec - interval[0] >= rules.own_stoppage_lead_sec - _FLOAT_EPSILON_SEC
        and _overlap(interval, cause_sec, goal_sec) > 0.0
    ]
    active = _raw_active_time(intervening, cause_sec, goal_sec)
    outcome = GoalLinkOutcome.LINKED
    if intervening and not window.stoppage_allowed:
        outcome = GoalLinkOutcome.STOPPAGE_INTERVENED
    elif active > window.max_active_sec + _FLOAT_EPSILON_SEC:
        outcome = GoalLinkOutcome.OUTSIDE_WINDOW
    reported = round(active, _TIME_DECIMALS)
    return GoalLinkDecision(goal_index, outcome, cause_index, window.cause_class, reported)


def _overlap(interval: Interval, t0: float, t1: float) -> float:
    return max(0.0, min(interval[1], t1) - max(interval[0], t0))


def _merged(intervals: Sequence[Interval]) -> list[Interval]:
    """Union of possibly overlapping intervals, so no stoppage time is subtracted twice."""
    merged: list[Interval] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged
