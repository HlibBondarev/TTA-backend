"""Places of the events on the field and in the goal, in the coordinates of the TTA reports.

The contract is in ``README.md``, Section 8.1, and in ``docs/match-studio-roadmap.md``, Section 2.5:

* A place on the field is told from the view of the team of the event. ``x`` runs from its own goal
  line (0) to the attacked one (100), ``y`` from the left (0) to the right (100) when facing it. The
  teams attack in opposite directions, so for the other one it is ``(100 - x, 100 - y)``.
* A place on the shot map is told from the view of the field, so it is the same for both teams.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.draft_models import StudioDraftEvent

Point = tuple[float, float]

_MAX_PERCENT = 100.0
_DECIMALS = 2
_CENTER: Point = (50.0, 50.0)

PENALTY_DISTANCE_M = 5.0
# Length of a pool whose configured length leaves no room for a penalty throw.
_STANDARD_FIELD_LENGTH_M = 25.0

# The goal mouth on the default shot map, whose view box is ``0 0 615 247.5``. The water is at the
# bottom of the picture, and the shot map counts from there.
_MAP_WIDTH, _MAP_HEIGHT = 615.0, 247.5
_LEFT_POST, _RIGHT_POST = 157.5, 457.5
_CROSSBAR_HEIGHT = 90.0
# A ball that misses the goal by more than this many goals was not measured but made up.
_MAX_GOALS_AWAY = 5.0

_GOAL_PAIR = frozenset({wp.GOAL, wp.GOAL_CONCEDED})
_SAVED_SHOT_PAIR = frozenset({wp.SHOT_ON_GOAL, wp.SAVE})
_SAVED_PENALTY_PAIR = frozenset({wp.PENALTY_MISSED, wp.SAVE})
# Both players are at the same place. A field block is not among them: the blocking player may be
# far from the shooter.
_ONE_PLACE_PAIRS = frozenset(
    {
        _GOAL_PAIR,
        _SAVED_SHOT_PAIR,
        _SAVED_PENALTY_PAIR,
        frozenset({wp.PENALTY_COMMITTED, wp.PENALTY_EARNED}),
        frozenset({wp.EXCLUSION, wp.EXCLUSION_EARNED}),
        frozenset({wp.SPRINT_WON, wp.SPRINT_LOST}),
    }
)
_ONE_SHOT_PAIRS = frozenset({_GOAL_PAIR, _SAVED_SHOT_PAIR, _SAVED_PENALTY_PAIR})
_SPRINTS = frozenset({wp.SPRINT_WON, wp.SPRINT_LOST})
# A steal and the turnover that it caused are two reports of one moment.
_ONE_MOMENT_SEC = 2.0


@dataclass(frozen=True, slots=True)
class EventPlace:
    """Where an event happened, as far as that is known.

    Attributes:
        location: Place on the field from the view of the team of the event.
        shot_location: Place on the shot map.
    """

    location: Point | None = None
    shot_location: Point | None = None

    def for_other_team(self) -> EventPlace:
        """Return the same place from the view of the other team."""
        location = None if self.location is None else _mirrored(self.location)
        return EventPlace(location, self.shot_location)


NO_PLACE = EventPlace()


def seen_place(
    location_x: float | None,
    location_y: float | None,
    target_x: float | None,
    target_y: float | None,
) -> EventPlace:
    """Return the place that the vision model reported; half a pair or nonsense counts as nothing.

    Args:
        location_x: Percentage of the field towards the attacked goal.
        location_y: Percentage of the field from left to right.
        target_x: Where the ball reached the goal: 0 is the left post and 1 the right one.
        target_y: The same from the water (0) to the crossbar (1).
    """
    location = _complete(location_x, location_y, 0.0, _MAX_PERCENT)
    target = _complete(target_x, target_y, -_MAX_GOALS_AWAY, 1.0 + _MAX_GOALS_AWAY)
    return EventPlace(
        location=None if location is None else _rounded(*location),
        shot_location=None if target is None else on_shot_map(*target),
    )


def first_known(places: Iterable[EventPlace]) -> EventPlace:
    """Return the first known place on the field and the first known one on the shot map."""
    known = list(places)
    return EventPlace(
        location=next((p.location for p in known if p.location is not None), None),
        shot_location=next((p.shot_location for p in known if p.shot_location is not None), None),
    )


def on_shot_map(target_x: float, target_y: float) -> Point:
    """Turn a place in or around the goal mouth into percentages of the shot map.

    Args:
        target_x: 0 is the left post and 1 the right one; a ball that goes wide lies outside.
        target_y: 0 is the water and 1 the crossbar; a ball that goes over it is higher.
    """
    x = _LEFT_POST + target_x * (_RIGHT_POST - _LEFT_POST)
    y = target_y * _CROSSBAR_HEIGHT
    return _rounded(
        _clamped(x / _MAP_WIDTH * _MAX_PERCENT), _clamped(y / _MAP_HEIGHT * _MAX_PERCENT)
    )


class EventPlacer:
    """Tells where the events of one action happened, for the team that did it and the other."""

    def __init__(self, field_length_m: float) -> None:
        """Prepare for a pool.

        Args:
            field_length_m: Length of the field in meters.
        """
        has_room = math.isfinite(field_length_m) and field_length_m > PENALTY_DISTANCE_M
        length_m = field_length_m if has_room else _STANDARD_FIELD_LENGTH_M
        shooter_x = (length_m - PENALTY_DISTANCE_M) / length_m * _MAX_PERCENT
        self._penalty_spot = _rounded(shooter_x, _CENTER[1])

    def acting(
        self, definition_id: EventDefinitionId, seen: EventPlace, *, is_penalty_throw: bool = False
    ) -> EventPlace:
        """Return the place for the team that acted; the rules know some better than the video.

        Args:
            definition_id: Event of this team.
            seen: Place that the video shows.
            is_penalty_throw: Whether a goal was scored from a penalty.
        """
        location = seen.location
        if definition_id in _SPRINTS:
            location = _CENTER
        elif is_penalty_throw or definition_id == wp.PENALTY_MISSED:
            location = self._penalty_spot
        return EventPlace(location, seen.shot_location)

    @staticmethod
    def reacting(
        acting_id: EventDefinitionId, other_id: EventDefinitionId, place: EventPlace
    ) -> EventPlace:
        """Return the place for the other team, if both events happen at the same one.

        Args:
            acting_id: Event of the team that acted.
            other_id: Event of the other team.
            place: Place for the team that acted.
        """
        pair = frozenset({acting_id, other_id})
        mirrored = place.for_other_team()
        return EventPlace(
            location=mirrored.location if pair in _ONE_PLACE_PAIRS else None,
            shot_location=mirrored.shot_location if pair in _ONE_SHOT_PAIRS else None,
        )


def coordinates_of(definition: EventDefinition, place: EventPlace) -> dict[str, float | None]:
    """Return the coordinate fields of a draft event; TTA only stores shot places of shots."""
    location_x, location_y = place.location or (None, None)
    shot = place.shot_location if definition.is_shot else None
    shot_x, shot_y = shot or (None, None)
    return {
        "location_x": location_x,
        "location_y": location_y,
        "shot_location_x": shot_x,
        "shot_location_y": shot_y,
    }


def share_turnover_places(events: Sequence[StudioDraftEvent]) -> None:
    """Let a steal and the turnover that it caused tell each other their place.

    The video reports them as two actions, so one of them may lack its place.

    Args:
        events: Events of both teams, changed in place.
    """
    for steal, turnover in _steals_with_turnovers(events):
        for known, unknown in ((steal, turnover), (turnover, steal)):
            if unknown.location_x is None and known.location_x is not None:
                place = _mirrored((known.location_x, known.location_y or 0.0))
                unknown.location_x, unknown.location_y = place
                break


def _steals_with_turnovers(
    events: Sequence[StudioDraftEvent],
) -> Iterator[tuple[StudioDraftEvent, StudioDraftEvent]]:
    turnovers = [e for e in events if e.event_definition_id == wp.TURNOVER]
    for steal in (e for e in events if e.event_definition_id == wp.STEAL):
        together = [turnover for turnover in turnovers if _is_one_moment(steal, turnover)]
        if together:
            yield steal, min(together, key=lambda turnover: _seconds_between(steal, turnover))


def _is_one_moment(first: StudioDraftEvent, second: StudioDraftEvent) -> bool:
    return (
        first.team_side != second.team_side
        and first.period_number == second.period_number
        and _seconds_between(first, second) <= _ONE_MOMENT_SEC
    )


def _seconds_between(first: StudioDraftEvent, second: StudioDraftEvent) -> float:
    if first.video_time_sec is None or second.video_time_sec is None:
        return math.inf
    return abs(first.video_time_sec - second.video_time_sec)


def _complete(x: float | None, y: float | None, lowest: float, highest: float) -> Point | None:
    """Return a pair of numbers if both are there and in range."""
    if x is None or y is None:
        return None
    # Comparisons with NaN are false.
    is_valid = lowest <= x <= highest and lowest <= y <= highest
    return (x, y) if is_valid else None


def _mirrored(point: Point) -> Point:
    return _rounded(_MAX_PERCENT - point[0], _MAX_PERCENT - point[1])


def _clamped(percent: float) -> float:
    return min(max(percent, 0.0), _MAX_PERCENT)


def _rounded(x: float, y: float) -> Point:
    return round(x, _DECIMALS), round(y, _DECIMALS)
