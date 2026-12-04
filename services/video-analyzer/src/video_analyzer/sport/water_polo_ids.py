"""Water polo system identifiers mirrored from ``03-Infrastructure-and-Seed.sql``.

These UUIDs are the only identity behind water polo role checks. ``test_seed_drift`` parses the
seed script and fails when this module and the seed diverge.
"""

from __future__ import annotations

from uuid import UUID

from video_analyzer.sport.ids import EventDefinitionId, PositionId, SportId


def _event(value: str) -> EventDefinitionId:
    return EventDefinitionId(UUID(value))


SPORT_ID = SportId(UUID("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f"))

GOALKEEPER_POSITION_ID = PositionId(UUID("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61"))

# Positive system event definitions (13).
GOAL = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57")
STEAL = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f51")
KEY_PASS = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f52")
DRIBBLE_ADVANCE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f53")
SHOT_ON_GOAL = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f54")
SAVE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55")
FIELD_BLOCK = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f56")
ASSIST = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f58")
FAST_TRANSITION = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f59")
EXCLUSION_EARNED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f60")
COUNTER_ATTACK_STOPPED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61")
SPRINT_WON = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f62")
PENALTY_EARNED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f63")

# Negative system event definitions (21).
GOAL_CONCEDED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f72")
TURNOVER = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f64")
BAD_PASS = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f65")
POSITIONAL_ERROR_OFFENSE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f66")
POSITIONAL_ERROR_DEFENSE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f67")
PLAYER_BEATEN = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f68")
OFFENSIVE_FOUL = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f69")
MISSED_SHOT = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70")
SHOT_BLOCKED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f71")
GOALKEEPER_ERROR = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f81")
EXCLUSION = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f73")
SLOW_TRANSITION_OFFENSE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f74")
SLOW_TRANSITION_DEFENSE = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f75")
COUNTER_ATTACK_CONCEDED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f76")
BALL_UNDER = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f77")
SPRINT_LOST = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f78")
PENALTY_COMMITTED = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f79")
RED_CARD_18S = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f83")
RED_CARD_4MIN = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f80")
RED_CARD_PENALTY = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f84")
OWN_GOAL = _event("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f82")

POSITIVE_EVENT_DEFINITION_IDS: frozenset[EventDefinitionId] = frozenset(
    {
        GOAL,
        STEAL,
        KEY_PASS,
        DRIBBLE_ADVANCE,
        SHOT_ON_GOAL,
        SAVE,
        FIELD_BLOCK,
        ASSIST,
        FAST_TRANSITION,
        EXCLUSION_EARNED,
        COUNTER_ATTACK_STOPPED,
        SPRINT_WON,
        PENALTY_EARNED,
    }
)
NEGATIVE_EVENT_DEFINITION_IDS: frozenset[EventDefinitionId] = frozenset(
    {
        GOAL_CONCEDED,
        TURNOVER,
        BAD_PASS,
        POSITIONAL_ERROR_OFFENSE,
        POSITIONAL_ERROR_DEFENSE,
        PLAYER_BEATEN,
        OFFENSIVE_FOUL,
        MISSED_SHOT,
        SHOT_BLOCKED,
        GOALKEEPER_ERROR,
        EXCLUSION,
        SLOW_TRANSITION_OFFENSE,
        SLOW_TRANSITION_DEFENSE,
        COUNTER_ATTACK_CONCEDED,
        BALL_UNDER,
        SPRINT_LOST,
        PENALTY_COMMITTED,
        RED_CARD_18S,
        RED_CARD_4MIN,
        RED_CARD_PENALTY,
        OWN_GOAL,
    }
)
SYSTEM_EVENT_DEFINITION_IDS: frozenset[EventDefinitionId] = (
    POSITIVE_EVENT_DEFINITION_IDS | NEGATIVE_EVENT_DEFINITION_IDS
)
"""Allowlist of the 34 water polo system event definitions."""

GOAL_ROLE_EVENT_DEFINITION_IDS: frozenset[EventDefinitionId] = frozenset({GOAL, GOAL_CONCEDED})
"""Scored and conceded goals: never flagged ``isLeadToGoal`` (they are what a cause leads to)."""
