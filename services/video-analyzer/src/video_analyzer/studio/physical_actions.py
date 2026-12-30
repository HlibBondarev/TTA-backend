"""Neutral actions seen in the video and the TTA events they mean for both teams."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.draft_models import StudioReviewReason
from video_analyzer.studio.protocol_models import CapColor
from video_analyzer.studio.spatial_coords import NO_PLACE, EventPlace


class PhysicalAction(StrEnum):
    """What a player did, told without the view of either team."""

    GOAL = "GOAL"
    OWN_GOAL = "OWN_GOAL"
    SHOT_SAVED = "SHOT_SAVED"
    SHOT_POST = "SHOT_POST"
    SHOT_BLOCKED = "SHOT_BLOCKED"
    SHOT_MISSED = "SHOT_MISSED"
    PENALTY_SAVED = "PENALTY_SAVED"
    PENALTY_MISSED = "PENALTY_MISSED"
    PENALTY_FOUL = "PENALTY_FOUL"
    EXCLUSION = "EXCLUSION"
    RED_CARD = "RED_CARD"
    SPRINT_WON = "SPRINT_WON"
    ASSIST = "ASSIST"
    KEY_PASS = "KEY_PASS"
    STEAL = "STEAL"
    BAD_PASS = "BAD_PASS"
    TURNOVER = "TURNOVER"
    BALL_UNDER = "BALL_UNDER"
    OFFENSIVE_FOUL = "OFFENSIVE_FOUL"
    PLAYER_BEATEN = "PLAYER_BEATEN"
    GOALKEEPER_ERROR = "GOALKEEPER_ERROR"
    TIMEOUT = "TIMEOUT"


@dataclass(frozen=True, slots=True)
class ActionRule:
    """How one action is described to the vision model and what it counts as.

    Attributes:
        acting: Event of the team of the acting player.
        description: Definition of the action for the prompt.
        mirrored: Event of the other team for the same action, if there is one.
        secondary: The second player of the action, whose box the prompt asks for.
        mirror_needs_secondary: The other team only gets its event if that player was seen.
    """

    acting: EventDefinitionId
    description: str
    mirrored: EventDefinitionId | None = None
    secondary: str | None = None
    mirror_needs_secondary: bool = False


ACTION_RULES: Mapping[PhysicalAction, ActionRule] = MappingProxyType(
    {
        PhysicalAction.GOAL: ActionRule(
            wp.GOAL,
            "a shot, in open play or from a penalty, crosses the goal line; acting: the scorer",
            mirrored=wp.GOAL_CONCEDED,
        ),
        PhysicalAction.OWN_GOAL: ActionRule(
            wp.OWN_GOAL,
            "a player puts the ball into the goal of the player's own team; acting: that player",
        ),
        PhysicalAction.SHOT_SAVED: ActionRule(
            wp.SHOT_ON_GOAL,
            "a shot in open play is stopped by the goalkeeper; acting: the shooter",
            mirrored=wp.SAVE,
        ),
        # Nobody is credited with a save when only the goal frame stopped the ball.
        PhysicalAction.SHOT_POST: ActionRule(
            wp.SHOT_ON_GOAL,
            "a shot in open play hits the goalpost or the crossbar and stays out, untouched by "
            "the goalkeeper; acting: the shooter",
        ),
        PhysicalAction.SHOT_BLOCKED: ActionRule(
            wp.SHOT_BLOCKED,
            "a field player of the other team blocks a shot before it reaches the goalkeeper or "
            "the goal; acting: the shooter",
            mirrored=wp.FIELD_BLOCK,
            secondary="the blocking player",
        ),
        PhysicalAction.SHOT_MISSED: ActionRule(
            wp.MISSED_SHOT,
            "a shot in open play goes wide of or over the goal, untouched; acting: the shooter",
        ),
        PhysicalAction.PENALTY_SAVED: ActionRule(
            wp.PENALTY_MISSED,
            "a penalty throw is stopped by the goalkeeper; acting: the shooter",
            mirrored=wp.SAVE,
        ),
        PhysicalAction.PENALTY_MISSED: ActionRule(
            wp.PENALTY_MISSED,
            "a penalty throw misses the goal or hits its frame; acting: the shooter",
        ),
        PhysicalAction.PENALTY_FOUL: ActionRule(
            wp.PENALTY_COMMITTED,
            "a defender commits a foul for which the referee awards a penalty; acting: the "
            "defender who fouled",
            mirrored=wp.PENALTY_EARNED,
            secondary="the player who was fouled",
        ),
        PhysicalAction.EXCLUSION: ActionRule(
            wp.EXCLUSION,
            "the referee excludes a player temporarily to the re-entry area; acting: the "
            "excluded player",
            mirrored=wp.EXCLUSION_EARNED,
            secondary="the player who was fouled, or null if nobody was (a technical exclusion)",
            mirror_needs_secondary=True,
        ),
        PhysicalAction.RED_CARD: ActionRule(
            wp.RED_CARD,
            "the referee excludes a player for the rest of the match; acting: that player",
        ),
        PhysicalAction.SPRINT_WON: ActionRule(
            wp.SPRINT_WON,
            "a swimmer reaches the ball first in the swim-off at the start of a period; acting: "
            "the winner",
            mirrored=wp.SPRINT_LOST,
            secondary="the beaten swimmer",
        ),
        PhysicalAction.ASSIST: ActionRule(
            wp.ASSIST, "a pass leads directly to a goal; acting: the passer"
        ),
        PhysicalAction.KEY_PASS: ActionRule(
            wp.KEY_PASS,
            "a pass creates a clear chance that does not end in a goal; acting: the passer",
        ),
        PhysicalAction.STEAL: ActionRule(
            wp.STEAL,
            "a player takes the ball from an opposing field player or intercepts a pass; acting: "
            "the player who won the ball",
        ),
        PhysicalAction.BAD_PASS: ActionRule(
            wp.BAD_PASS, "a pass goes to an opponent or out of play; acting: the passer"
        ),
        PhysicalAction.TURNOVER: ActionRule(
            wp.TURNOVER,
            "a player loses the ball other than by a pass or a shot; acting: the player who "
            "lost it",
        ),
        PhysicalAction.BALL_UNDER: ActionRule(
            wp.BALL_UNDER,
            "the referee penalizes a player who holds the ball under water; acting: that player",
        ),
        PhysicalAction.OFFENSIVE_FOUL: ActionRule(
            wp.OFFENSIVE_FOUL,
            "a player of the attacking team commits a foul and the ball changes hands; acting: "
            "the player who fouled",
        ),
        PhysicalAction.PLAYER_BEATEN: ActionRule(
            wp.PLAYER_BEATEN,
            "an attacker swims or turns past a defender one on one; acting: the beaten defender",
        ),
        PhysicalAction.GOALKEEPER_ERROR: ActionRule(
            wp.GOALKEEPER_ERROR,
            "a goalkeeper makes a clear mistake with the ball; acting: the goalkeeper",
        ),
        PhysicalAction.TIMEOUT: ActionRule(
            wp.TIMEOUT, "a team takes a timeout; acting: the team that asked for it"
        ),
    }
)

GOAL_ACTIONS: frozenset[PhysicalAction] = frozenset({PhysicalAction.GOAL, PhysicalAction.OWN_GOAL})

GOAL_REPORT_ACTIONS: frozenset[PhysicalAction] = GOAL_ACTIONS | {PhysicalAction.ASSIST}
"""Right after a goal these are probably late reports about the same goal, not live play."""

DEAD_TIME_ACTIONS: frozenset[PhysicalAction] = frozenset(
    {
        PhysicalAction.PENALTY_SAVED,
        PhysicalAction.PENALTY_MISSED,
        PhysicalAction.RED_CARD,
        PhysicalAction.TIMEOUT,
    }
)
"""These happen, or may happen, while the clock stands still."""

ONE_TEAM_ACTIONS: frozenset[PhysicalAction] = frozenset(
    {
        *GOAL_ACTIONS,
        PhysicalAction.SHOT_SAVED,
        PhysicalAction.SHOT_POST,
        PhysicalAction.SHOT_BLOCKED,
        PhysicalAction.SHOT_MISSED,
        PhysicalAction.PENALTY_SAVED,
        PhysicalAction.PENALTY_MISSED,
        PhysicalAction.SPRINT_WON,
    }
)
"""Only one team can do these at a time: two reports with different caps are one action."""


@dataclass(slots=True)
class PhysicalEvent:
    """One action seen in the video.

    Attributes:
        action: What happened.
        acting_color: Cap color of the field players of the acting team; ``None`` if it was not
            recognized. Only a protocol row can tell the team of such an action.
        candidate: Time, place and doubts; its definition is the event of the acting team.
        secondary_bbox: Box of the second player of the action.
        color_at_goal: Cap color of the team that does this at the goal where it was seen;
            ``None`` if the goal does not tell the team.
        is_team_disputed: Whether another report of the same action named the other team.
        hinted_lineup_ids: Players whose roster fouls without a protocol row this may be.
        place: Where it happened, from the view of the acting team.
    """

    action: PhysicalAction
    acting_color: CapColor | None
    candidate: Pass1EventCandidate
    secondary_bbox: list[float] | None = None
    color_at_goal: CapColor | None = None
    is_team_disputed: bool = False
    hinted_lineup_ids: list[UUID] = field(default_factory=list)
    place: EventPlace = NO_PLACE

    @property
    def video_time_sec(self) -> float:
        """Time of the action in the review video."""
        return self.candidate.video_time_sec

    @property
    def team_doubt(self) -> StudioReviewReason | None:
        """Why the acting team has to be checked; ``None`` if nothing speaks against it."""
        if self.is_team_disputed or self.color_at_goal not in (None, self.acting_color):
            return StudioReviewReason.ACTING_TEAM_UNCERTAIN
        if self.acting_color is not None and self.candidate.cap_color_hint is None:
            return StudioReviewReason.ACTING_TEAM_DERIVED_FROM_GOAL_SIDE
        return None

    def describe(self) -> str:
        """Return a short text for warnings."""
        return (
            f"{self.action.value} by {self.acting_color or 'an unknown team'} at "
            f"{self.video_time_sec:.1f}s (period {self.candidate.period_number})"
        )


def build_action_catalog(catalog: Iterable[EventDefinition]) -> list[EventDefinition]:
    """Return one definition per action, with the action as its prompt code.

    Actions whose event is missing in the match snapshot are left out.
    """
    by_id = {definition.event_definition_id: definition for definition in catalog}
    return [
        replace(by_id[rule.acting], prompt_code=action.value)
        for action, rule in ACTION_RULES.items()
        if rule.acting in by_id
    ]
