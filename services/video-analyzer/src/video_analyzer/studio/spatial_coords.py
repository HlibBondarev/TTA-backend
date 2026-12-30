"""Places of the events on the field and in the goal, in the coordinates of the TTA reports.

The contract is in ``README.md``, Section 8.1, and in ``docs/match-studio-roadmap.md``, Section 2.5:

* A place on the field is told from the view of the team of the event. ``x`` runs from its own goal
  line (0) to the attacked one (100), ``y`` from the left (0) to the right (100) when facing it. The
  teams attack in opposite directions, so for the other one it is ``(100 - x, 100 - y)``.
* A place on the shot map is told from the view of the field, so it is the same for both teams.

Which events of the two teams share their place is data: the event definition pairs of the match
snapshot tell it for every sport.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import combinations

from video_analyzer.schemas.request import EventDefinitionPairSnapshot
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

_SPRINTS = frozenset({wp.SPRINT_WON, wp.SPRINT_LOST})
# Two reports of one moment, such as a steal and the turnover that it caused, are this close.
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

    def __init__(self, field_length_m: float, pairs: Iterable[EventDefinitionPairSnapshot]) -> None:
        """Prepare for a match.

        Args:
            field_length_m: Length of the field in meters.
            pairs: Event definition pairs of the match snapshot.
        """
        has_room = math.isfinite(field_length_m) and field_length_m > PENALTY_DISTANCE_M
        length_m = field_length_m if has_room else _STANDARD_FIELD_LENGTH_M
        shooter_x = (length_m - PENALTY_DISTANCE_M) / length_m * _MAX_PERCENT
        self._penalty_spot = _rounded(shooter_x, _CENTER[1])
        self._pairs = {
            frozenset({pair.first_event_definition_id, pair.second_event_definition_id}): pair
            for pair in pairs
        }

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

    def reacting(
        self, acting_id: EventDefinitionId, other_id: EventDefinitionId, place: EventPlace
    ) -> EventPlace:
        """Return the place for the other team, as far as the pair of both events shares it.

        Args:
            acting_id: Event of the team that acted.
            other_id: Event of the other team.
            place: Place for the team that acted.
        """
        pair = self._pairs.get(frozenset({acting_id, other_id}))
        if pair is None:
            return NO_PLACE
        mirrored = place.for_other_team()
        return EventPlace(
            location=mirrored.location if pair.sync_field_mirrored else None,
            shot_location=mirrored.shot_location if pair.sync_shot_location else None,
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


def share_places_by_proximity(
    events: Sequence[StudioDraftEvent], pairs: Iterable[EventDefinitionPairSnapshot]
) -> None:
    """Let two separate reports of one moment tell each other their place on the field.

    The video reports a steal and the turnover that it caused as two actions without a link, so
    one of them may lack its place. The pairs tell which events may belong together like that.

    Args:
        events: Events of both teams, changed in place.
        pairs: Event definition pairs of the match snapshot; only those that share the place on
            the field and allow to be found by time count.
    """
    for first, second in _reports_of_one_moment(events, _partner_ids(pairs)):
        for known, unknown in ((first, second), (second, first)):
            if unknown.location_x is None and known.location_x is not None:
                place = _mirrored((known.location_x, known.location_y or 0.0))
                unknown.location_x, unknown.location_y = place
                break


def _partner_ids(
    pairs: Iterable[EventDefinitionPairSnapshot],
) -> Mapping[EventDefinitionId, set[EventDefinitionId]]:
    """Map every event that may be found by time to the events that it may belong to."""
    partners: dict[EventDefinitionId, set[EventDefinitionId]] = defaultdict(set)
    for pair in pairs:
        if pair.infer_by_proximity and pair.sync_field_mirrored:
            partners[pair.first_event_definition_id].add(pair.second_event_definition_id)
            partners[pair.second_event_definition_id].add(pair.first_event_definition_id)
    return partners


def _reports_of_one_moment(
    events: Sequence[StudioDraftEvent],
    partners: Mapping[EventDefinitionId, set[EventDefinitionId]],
) -> Iterator[tuple[StudioDraftEvent, StudioDraftEvent]]:
    """Yield the events that are the closest possible partner of each other.

    An event whose closest partner has a closer one itself stays alone. So every event belongs to
    at most one other, and none gets the partner of another event.
    """
    unlinked = [e for e in events if e.event_definition_id in partners and not e.mirrored_event_id]
    # Of two partners at the same distance both sides prefer the same, earlier pair.
    links = sorted(
        (_seconds_between(first, second), index, other_index)
        for (index, first), (other_index, second) in combinations(enumerate(unlinked), 2)
        if second.event_definition_id in partners[first.event_definition_id]
        and _is_one_moment(first, second)
    )
    closest: dict[int, tuple[float, int, int]] = {}
    for link in links:
        for index in link[1:]:
            closest.setdefault(index, link)
    for link in links:
        _, index, other_index = link
        if closest[index] == closest[other_index] == link:
            yield unlinked[index], unlinked[other_index]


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
