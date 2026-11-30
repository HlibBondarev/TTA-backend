"""Deterministic polarity repair of side-dependent events against the match orientation.

Runs after verification and chronological period segmentation. An event's absolute
``pool_zone_hint`` (``left_goal``, ``right_attack_zone``) tells at which goal it happened; when
that goal contradicts the goal the sport profile expects for the event (see
:attr:`SportProfile.goal_side_rules`), the event is relabelled to its counterpart (``Save`` <->
``Shot on Goal``, ``Goal`` <-> ``Goal`` conceded) or dropped (a ``Missed Shot`` at the tracked
team's own goal). Opposite-polarity goal twins at the same moment are settled first: the twin
consistent with the orientation is kept. Relative hints (``tracked_goal``) never trigger a repair.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from video_analyzer.pass1.models import GoalSide, Pass1EventCandidate
from video_analyzer.pipeline.orientation import ORIENTATION_UNRESOLVED, MatchOrientation
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import GoalSideRule, SportProfile, zone_side

TWIN_WINDOW_SEC: float = 1.0
"""Opposite-polarity twins closer than this many seconds are the same moment."""

POLARITY_REPAIRED_REASON: str = "ORIENTATION_POLARITY_REPAIRED"
RELABEL_REASON: str = "SIDE_CONTRADICTS_ORIENTATION"
DROP_REASON: str = "EVENT_AT_WRONG_GOAL"
TWIN_REASON: str = "GOAL_TWIN_CONTRADICTS_ORIENTATION"
COUNTERPART_MISSING_REASON: str = "ORIENTATION_COUNTERPART_MISSING"

RepairAction = Literal["relabel", "drop"]
LivenessCheck = Callable[[Pass1EventCandidate], bool]
"""Returns True when an event survives the dead-time filter."""


def _always_live(_event: Pass1EventCandidate) -> bool:
    return True


@dataclass(frozen=True, slots=True)
class PolarityRepair:
    """One deterministic repair, recorded in the draft diagnostics."""

    action: RepairAction
    reason: str
    video_time_sec: float
    period_number: int
    pool_zone_hint: str | None
    defended_side: GoalSide
    from_event_definition_id: EventDefinitionId
    to_event_definition_id: EventDefinitionId | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "reason": self.reason,
            "videoTimeSec": self.video_time_sec,
            "periodNumber": self.period_number,
            "poolZoneHint": self.pool_zone_hint,
            "defendedSide": self.defended_side,
            "fromEventDefinitionId": str(self.from_event_definition_id),
            "toEventDefinitionId": (
                str(self.to_event_definition_id) if self.to_event_definition_id else None
            ),
        }


@dataclass(slots=True)
class PolarityRepairResult:
    """Surviving events (input order kept), the repairs applied and warnings."""

    events: list[Pass1EventCandidate]
    repairs: list[PolarityRepair] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _SideCheck:
    """An event whose observed goal contradicts the orientation."""

    rule: GoalSideRule
    defended_side: GoalSide


def _contradiction(
    event: Pass1EventCandidate,
    orientation: MatchOrientation,
    rules: Mapping[EventDefinitionId, GoalSideRule],
) -> _SideCheck | None:
    """Return the violated rule when the event's absolute zone contradicts the orientation."""
    rule = rules.get(event.definition.event_definition_id)
    observed = zone_side(event.pool_zone_hint)
    defended = orientation.defended_side(event.period_number)
    if rule is None or observed is None or defended is None:
        return None
    expected = defended if rule.expected_goal == "defended" else _other(defended)
    return _SideCheck(rule, defended) if observed != expected else None


def _other(side: GoalSide) -> GoalSide:
    return "right" if side == "left" else "left"


def _add_reason(event: Pass1EventCandidate, reason: str) -> None:
    event.needs_review = True
    if reason not in event.review_reasons:
        event.review_reasons.append(reason)


def _record(
    event: Pass1EventCandidate,
    check: _SideCheck,
    action: RepairAction,
    reason: str,
    target: EventDefinitionId | None = None,
) -> PolarityRepair:
    return PolarityRepair(
        action=action,
        reason=reason,
        video_time_sec=event.video_time_sec,
        period_number=event.period_number,
        pool_zone_hint=event.pool_zone_hint,
        defended_side=check.defended_side,
        from_event_definition_id=event.definition.event_definition_id,
        to_event_definition_id=target,
    )


def _describe(definition: EventDefinition) -> str:
    """Name plus polarity: goal and conceded goal can share the same name."""
    return f"'{definition.name}' ({'POSITIVE' if definition.is_positive else 'NEGATIVE'})"


def _label(event: Pass1EventCandidate) -> str:
    return f"{_describe(event.definition)} at {event.video_time_sec}s"


class PolarityRepairer:
    """Applies the twin rule and the side rules of a sport profile."""

    def __init__(
        self,
        profile: SportProfile,
        catalog: Sequence[EventDefinition],
        tracked_cap_color_hint: str | None = None,
        twin_window_sec: float = TWIN_WINDOW_SEC,
    ) -> None:
        self._profile = profile
        self._rules = profile.goal_side_rules
        self._catalog: Mapping[EventDefinitionId, EventDefinition] = {
            item.event_definition_id: item for item in catalog
        }
        self._tracked_hint = tracked_cap_color_hint
        self._twin_window_sec = twin_window_sec

    def repair(
        self,
        events: Sequence[Pass1EventCandidate],
        orientation: MatchOrientation,
        is_live: LivenessCheck | None = None,
    ) -> PolarityRepairResult:
        """Repair ``events`` (mutated in place) and return the survivors.

        Args:
            is_live: Tells whether an event survives the later dead-time filter. A twin is only
                dropped when the twin kept in its place is live; otherwise it stays and is
                relabelled by the single-event rule, so the goal itself is never lost.
        """
        result = PolarityRepairResult(events=list(events))
        if not orientation.is_resolved or not self._rules:
            return result
        dropped = self._drop_contradicting_twins(result, orientation, is_live or _always_live)
        for event in result.events:
            if id(event) not in dropped:
                self._repair_event(event, orientation, result, dropped)
        result.events = [event for event in result.events if id(event) not in dropped]
        return result

    # ------------------------------------------------------------------ twins

    def _is_twin(self, first: Pass1EventCandidate, second: Pass1EventCandidate) -> bool:
        pair = (first.definition.event_definition_id, second.definition.event_definition_id)
        close = abs(first.video_time_sec - second.video_time_sec) <= self._twin_window_sec
        return close and any(
            pair in ((a, b), (b, a)) for a, b in self._profile.orientation_twin_pairs
        )

    def _drop_contradicting_twins(
        self,
        result: PolarityRepairResult,
        orientation: MatchOrientation,
        is_live: LivenessCheck,
    ) -> set[int]:
        dropped: set[int] = set()
        events = result.events
        for index, first in enumerate(events):
            for second in events[index + 1 :]:
                if id(first) not in dropped and id(second) not in dropped:
                    self._settle_twin(first, second, orientation, is_live, result, dropped)
        return dropped

    def _settle_twin(
        self,
        first: Pass1EventCandidate,
        second: Pass1EventCandidate,
        orientation: MatchOrientation,
        is_live: LivenessCheck,
        result: PolarityRepairResult,
        dropped: set[int],
    ) -> None:
        if not self._is_twin(first, second):
            return
        loser = self._twin_loser(first, second, orientation)
        if loser is None:
            return
        event, check = loser
        keeper = second if event is first else first
        if not is_live(keeper):
            result.warnings.append(
                f"Orientation kept goal twin {_label(event)}: the twin consistent with the "
                "orientation lies in dead time."
            )
            return
        dropped.add(id(event))
        result.repairs.append(_record(event, check, "drop", TWIN_REASON))
        result.warnings.append(
            f"Orientation dropped goal twin {_label(event)}: its goal contradicts the resolved "
            "match orientation."
        )

    def _twin_loser(
        self,
        first: Pass1EventCandidate,
        second: Pass1EventCandidate,
        orientation: MatchOrientation,
    ) -> tuple[Pass1EventCandidate, _SideCheck] | None:
        """The twin to drop: the only one that contradicts the orientation, else ``None``."""
        first_check = _contradiction(first, orientation, self._rules)
        second_check = _contradiction(second, orientation, self._rules)
        if first_check is not None and second_check is None:
            return first, first_check
        if second_check is not None and first_check is None:
            return second, second_check
        return None

    # ------------------------------------------------------------------ single events

    def _repair_event(
        self,
        event: Pass1EventCandidate,
        orientation: MatchOrientation,
        result: PolarityRepairResult,
        dropped: set[int],
    ) -> None:
        check = _contradiction(event, orientation, self._rules)
        if check is None:
            return
        counterpart = check.rule.counterpart
        if counterpart is None:
            dropped.add(id(event))
            result.repairs.append(_record(event, check, "drop", DROP_REASON))
            result.warnings.append(
                f"Orientation dropped {_label(event)}: it happened at the goal the tracked "
                f"team defends ({check.defended_side})."
            )
            return
        target = self._catalog.get(counterpart)
        if target is None:
            _add_reason(event, COUNTERPART_MISSING_REASON)
            result.warnings.append(
                f"Orientation could not relabel {_label(event)}: counterpart {counterpart} is "
                "not in the event catalog; flagged for review."
            )
            return
        result.repairs.append(_record(event, check, "relabel", RELABEL_REASON, counterpart))
        result.warnings.append(
            f"Orientation relabelled {_label(event)} as {_describe(target)}: its goal "
            f"contradicts the resolved match orientation (defends {check.defended_side})."
        )
        self._relabel(event, target)

    def _relabel(self, event: Pass1EventCandidate, target: EventDefinition) -> None:
        actor_changed = self._profile.relabel_changes_actor(
            event.definition.event_definition_id, target.event_definition_id
        )
        event.definition = target
        if actor_changed:
            # The old box and cap color point at a player of the other role or team.
            event.actor_bbox_normalized = None
            event.cap_color_hint = self._profile.expected_actor_cap_color(
                target.event_definition_id, self._tracked_hint
            )
        _add_reason(event, POLARITY_REPAIRED_REASON)


def flag_side_dependent_events(events: Sequence[Pass1EventCandidate], profile: SportProfile) -> int:
    """Flag events a resolved orientation could have repaired with ``ORIENTATION_UNRESOLVED``.

    Returns:
        The number of flagged events (side-dependent events with an absolute zone hint).
    """
    rules = profile.goal_side_rules
    flagged = 0
    for event in events:
        if event.definition.event_definition_id in rules and zone_side(event.pool_zone_hint):
            _add_reason(event, ORIENTATION_UNRESOLVED)
            flagged += 1
    return flagged
