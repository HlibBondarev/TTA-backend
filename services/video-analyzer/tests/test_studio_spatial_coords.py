"""Places of the events on the field and on the shot map (#285, roadmap Section 2.5)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from google.genai import types as genai_types

from tests.protocol_support import studio_payload, studio_snapshot
from tests.studio_analysis_support import (
    OTHER_BOX,
    FakeVision,
    match_periods,
    physical,
    protocol_of,
    seen,
    studio_context,
    studio_project,
)
from tests.test_studio_draft_assembly import assemble, only, seen_only
from tests.test_studio_pass1_dual import watch
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.schemas.request import AnalysisOptions
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.aligned_match import AlignedMatch, PlacedRow, Placement
from video_analyzer.studio.draft_entry import DraftEntry
from video_analyzer.studio.dual_vision import PhysicalChunkResult, build_dual_response_schema
from video_analyzer.studio.physical_actions import PhysicalAction, PhysicalEvent
from video_analyzer.studio.spatial_coords import (
    NO_PLACE,
    EventPlace,
    EventPlacer,
    on_shot_map,
    seen_place,
)

Action = PhysicalAction
PERIODS = match_periods((1, 600.0))
PLACE = EventPlace((85.0, 30.0), (50.0, 18.18))


def _at(event: PhysicalEvent, place: EventPlace) -> PhysicalEvent:
    event.place = place
    return event


def _coordinates(entry: DraftEntry) -> tuple[float | None, ...]:
    event = entry.event
    return event.location_x, event.location_y, event.shot_location_x, event.shot_location_y


def _seen(*events: PhysicalEvent, **project: Any) -> list[DraftEntry]:
    return assemble(seen_only(*events), PERIODS, studio_project(**project))


def _with_field_length(length_m: float) -> Any:
    payload = studio_payload()
    payload["sportConfiguration"]["fieldLength"] = length_m
    return studio_project(studio_snapshot=payload)


def _in_protocol(
    row: Any, event: PhysicalEvent | None = None, project: Any = None, **values: Any
) -> list[DraftEntry]:
    (parsed,) = protocol_of([row]).events
    placed = PlacedRow(parsed, Placement.MATCHED, 100.0, event, **values)
    return assemble(AlignedMatch(rows=[placed], events=[], anchors=[]), PERIODS, project)


# --------------------------------------------------------------------- what the model reports


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        ((0.0, 0.0), (25.61, 0.0)),
        ((1.0, 1.0), (74.39, 36.36)),
        ((0.5, 0.5), (50.0, 18.18)),
        # Wide of the left post, and over the crossbar.
        ((-0.25, 0.2), (13.41, 7.27)),
        ((0.5, 1.5), (50.0, 54.55)),
        # The picture ends somewhere.
        ((3.0, 4.0), (100.0, 100.0)),
        ((-3.0, -1.0), (0.0, 0.0)),
    ],
)
def test_a_place_in_the_goal_is_projected_onto_the_shot_map(
    target: tuple[float, float], expected: tuple[float, float]
) -> None:
    assert on_shot_map(*target) == expected


def test_complete_pairs_are_kept_with_two_decimals() -> None:
    place = seen_place(88.127, 0.0, 0.5, 0.0)

    assert place == EventPlace((88.13, 0.0), (50.0, 0.0))


@pytest.mark.parametrize(
    "pair",
    [(None, 40.0), (40.0, None), (math.nan, 40.0), (40.0, math.inf), (-0.1, 40.0), (40.0, 100.1)],
)
def test_half_a_place_or_nonsense_counts_as_nothing(
    pair: tuple[float | None, float | None],
) -> None:
    assert seen_place(*pair, 0.5, 0.5) == EventPlace(None, (50.0, 18.18))


@pytest.mark.parametrize("pair", [(None, 0.5), (0.5, None), (math.nan, 0.5), (0.5, 60.0)])
def test_an_impossible_target_leaves_the_place_on_the_field(
    pair: tuple[float | None, float | None],
) -> None:
    assert seen_place(80.0, 40.0, *pair) == EventPlace((80.0, 40.0), None)


def test_the_prompt_asks_for_places_that_the_schema_allows_to_be_missing(tmp_path: Path) -> None:
    vision = FakeVision()
    watch(vision, PERIODS, tmp_path)
    fields = build_dual_response_schema(genai_types).properties["physical_events"].items

    for name in ("location_x", "location_y", "shot_target_x", "shot_target_y"):
        assert f"`{name}`" in vision.prompts[0]
        assert fields.properties[name].nullable
        assert name not in fields.required


def test_reports_of_overlapping_chunks_complete_each_other(tmp_path: Path) -> None:
    options = AnalysisOptions()
    shared_sec = options.pass1_chunk_duration_sec - options.pass1_overlap_sec / 2
    in_first = {"location_x": 80.0, "shot_target_x": 0.5, "shot_target_y": 0.5}
    in_second = {"location_x": 82.0, "location_y": 40.0}

    class TwoViews(FakeVision):
        def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
            self.events = [
                seen(shared_sec, "SHOT_SAVED", **(in_second if chunk.index else in_first))
            ]
            return super().analyze(chunk, prompt)

    (event,) = watch(TwoViews(), PERIODS, tmp_path, max_concurrency=1).events

    assert event.place == EventPlace((82.0, 40.0), (50.0, 18.18))


# --------------------------------------------------------------------- what the rules know


@pytest.mark.parametrize(
    ("length_m", "shooter_x", "goalkeeper_x"),
    [
        (25.0, 80.0, 20.0),
        (30.0, 83.33, 16.67),
        # Without room for a penalty throw the usual pool counts.
        (5.0, 80.0, 20.0),
        (0.0, 80.0, 20.0),
        (math.nan, 80.0, 20.0),
    ],
)
def test_a_penalty_is_thrown_from_five_meters(
    length_m: float, shooter_x: float, goalkeeper_x: float
) -> None:
    placer = EventPlacer(length_m, studio_snapshot().event_definition_pairs)

    shooter = placer.acting(wp.PENALTY_MISSED, PLACE)
    goalkeeper = placer.reacting(wp.PENALTY_MISSED, wp.SAVE, shooter)

    assert shooter == EventPlace((shooter_x, 50.0), PLACE.shot_location)
    assert goalkeeper == EventPlace((goalkeeper_x, 50.0), PLACE.shot_location)


def test_a_penalty_goal_of_the_protocol_overrides_what_was_seen() -> None:
    goal = _at(physical(Action.GOAL, "white", 100.0), PLACE)

    entries = _in_protocol((1, "5:06", "white", 9, "Г"), goal, is_penalty_throw=True)

    assert _coordinates(only(entries, wp.GOAL)) == (80.0, 50.0, 50.0, 18.18)
    assert _coordinates(only(entries, wp.GOAL_CONCEDED)) == (20.0, 50.0, 50.0, 18.18)


def test_the_length_of_the_pool_comes_from_the_snapshot() -> None:
    entries = _in_protocol(
        (1, "5:06", "white", 9, "Г"), project=_with_field_length(30.0), is_penalty_throw=True
    )

    assert _coordinates(only(entries, wp.GOAL)) == (83.33, 50.0, None, None)
    assert _coordinates(only(entries, wp.GOAL_CONCEDED)) == (16.67, 50.0, None, None)


def test_a_goal_from_open_play_keeps_what_was_seen() -> None:
    goal = _at(physical(Action.GOAL, "white", 100.0), PLACE)

    entries = _in_protocol((1, "5:06", "white", 9, "Г"), goal)

    assert _coordinates(only(entries, wp.GOAL)) == (85.0, 30.0, 50.0, 18.18)
    assert _coordinates(only(entries, wp.GOAL_CONCEDED)) == (15.0, 70.0, 50.0, 18.18)


def test_a_missed_penalty_and_its_save_know_their_place_without_the_video() -> None:
    entries = _in_protocol(
        (1, "5:06", "white", 9, "НР"), physical(Action.PENALTY_SAVED, "white", 100.0)
    )

    assert _coordinates(only(entries, wp.PENALTY_MISSED)) == (80.0, 50.0, None, None)
    assert _coordinates(only(entries, wp.SAVE)) == (20.0, 50.0, None, None)


def test_a_sprint_ends_in_the_middle() -> None:
    entries = _seen(_at(physical(Action.SPRINT_WON, "white", 5.0), PLACE))

    assert _coordinates(only(entries, wp.SPRINT_WON)) == (50.0, 50.0, None, None)
    assert _coordinates(only(entries, wp.SPRINT_LOST)) == (50.0, 50.0, None, None)


# --------------------------------------------------------------------- the view of both teams


MIRRORED = (15.0, 70.0)


@pytest.mark.parametrize(
    ("action", "acting", "other", "other_place"),
    [
        (Action.SHOT_SAVED, wp.SHOT_ON_GOAL, wp.SAVE, (*MIRRORED, 50.0, 18.18)),
        (Action.PENALTY_FOUL, wp.PENALTY_COMMITTED, wp.PENALTY_EARNED, (*MIRRORED, None, None)),
        (Action.EXCLUSION, wp.EXCLUSION, wp.EXCLUSION_EARNED, (*MIRRORED, None, None)),
        # The blocking player may be far from the shooter.
        (Action.SHOT_BLOCKED, wp.SHOT_BLOCKED, wp.FIELD_BLOCK, (None, None, None, None)),
    ],
)
def test_the_other_team_sees_the_same_place_from_its_own_side(
    action: PhysicalAction,
    acting: UUID,
    other: UUID,
    other_place: Sequence[float | None],
) -> None:
    entries = _seen(_at(physical(action, "white", 100.0, second=OTHER_BOX), PLACE))

    assert _coordinates(only(entries, acting))[:2] == (85.0, 30.0)
    assert _coordinates(only(entries, other)) == tuple(other_place)


@pytest.mark.parametrize(("action", "is_shot"), [(Action.SHOT_MISSED, True), (Action.STEAL, False)])
def test_only_shots_have_a_place_on_the_shot_map(action: PhysicalAction, is_shot: bool) -> None:
    (entry,) = _seen(_at(physical(action, "blue", 100.0), PLACE))

    shot_location = PLACE.shot_location if is_shot else (None, None)
    assert _coordinates(entry) == (*(PLACE.location or ()), *(shot_location or ()))


def test_an_own_goal_is_told_from_the_view_of_the_team_that_gets_it() -> None:
    # The blue player stood in front of the own goal, which the white team attacks.
    own_goal = _at(physical(Action.OWN_GOAL, "blue", 100.0), EventPlace((5.0, 60.0)))

    entries = _in_protocol((1, "5:06", "white", 9, "Г"), own_goal)

    assert _coordinates(only(entries, wp.GOAL, "home"))[:2] == (95.0, 40.0)
    assert _coordinates(only(entries, wp.GOAL_CONCEDED, "guest"))[:2] == (5.0, 60.0)


@pytest.mark.parametrize("knows_steal", [True, False])
def test_a_steal_and_its_turnover_share_their_place(knows_steal: bool) -> None:
    steal = physical(Action.STEAL, "white", 100.0)
    turnover = physical(Action.TURNOVER, "blue", 99.0)
    _at(steal if knows_steal else turnover, EventPlace((40.0, 20.0)))

    entries = _seen(turnover, steal)

    known, other = (wp.STEAL, wp.TURNOVER) if knows_steal else (wp.TURNOVER, wp.STEAL)
    assert _coordinates(only(entries, known)) == (40.0, 20.0, None, None)
    assert _coordinates(only(entries, other)) == (60.0, 80.0, None, None)


@pytest.mark.parametrize(
    ("project", "sides"),
    [
        pytest.param({"mode": "dual_team"}, {"home", "guest"}, id="both teams"),
        pytest.param({"mode": "single_team", "single_team_side": "home"}, {"home"}, id="home only"),
    ],
)
def test_a_steal_gets_the_place_of_a_turnover_even_if_only_one_team_is_analysed(
    project: dict[str, Any], sides: set[str]
) -> None:
    steal = physical(Action.STEAL, "white", 100.0)
    turnover = _at(physical(Action.TURNOVER, "blue", 99.0), EventPlace((40.0, 20.0)))
    # The save of the home team is the other side of a shot of the guest team.
    shot = physical(Action.SHOT_SAVED, "blue", 200.0)

    entries = _seen(turnover, steal, shot, **project)

    assert _coordinates(only(entries, wp.STEAL)) == (60.0, 80.0, None, None)
    ids = {entry.event.id for entry in entries}
    assert {entry.event.mirrored_event_id for entry in entries} <= {None, *ids}
    assert {entry.event.team_side for entry in entries} == sides
    has_other_side = only(entries, wp.SAVE).event.mirrored_event_id is not None
    assert has_other_side == ("guest" in sides)


@pytest.mark.parametrize(("color", "time_sec"), [("white", 100.5), ("blue", 103.0)])
def test_a_turnover_of_another_moment_or_team_stays_without_a_place(
    color: Any, time_sec: float
) -> None:
    steal = _at(physical(Action.STEAL, "white", 100.0), EventPlace((40.0, 20.0)))

    entries = _seen(steal, physical(Action.TURNOVER, color, time_sec))

    assert _coordinates(only(entries, wp.TURNOVER)) == (None, None, None, None)


@pytest.mark.parametrize("is_far_one_first", [True, False])
def test_a_steal_never_takes_the_turnover_of_a_closer_steal(is_far_one_first: bool) -> None:
    far = _at(physical(Action.STEAL, "white", 99.0), EventPlace((40.0, 20.0)))
    close = physical(Action.STEAL, "white", 100.6)
    turnover = physical(Action.TURNOVER, "blue", 100.5)

    entries = _seen(*([far, close] if is_far_one_first else [close, far]), turnover)

    # The closer steal does not know its place either, so nobody tells it to the turnover.
    assert _coordinates(only(entries, wp.TURNOVER)) == (None, None, None, None)


def test_each_of_two_turnovers_gets_the_place_of_its_own_steal() -> None:
    entries = _seen(
        _at(physical(Action.STEAL, "white", 100.0), EventPlace((40.0, 20.0))),
        physical(Action.TURNOVER, "blue", 100.4),
        _at(physical(Action.STEAL, "white", 101.5), EventPlace((70.0, 90.0))),
        physical(Action.TURNOVER, "blue", 101.2),
    )

    turnovers = [e for e in entries if e.event.event_definition_id == wp.TURNOVER]
    assert [_coordinates(e)[:2] for e in turnovers] == [(60.0, 80.0), (30.0, 10.0)]


@pytest.mark.parametrize("flag", ["inferByProximity", "syncFieldMirrored"])
def test_only_pairs_that_the_snapshot_allows_are_found_by_time(flag: str) -> None:
    payload = studio_payload()
    for pair in payload["eventDefinitionPairs"]:
        pair[flag] = False
    steal = _at(physical(Action.STEAL, "white", 100.0), EventPlace((40.0, 20.0)))

    entries = _seen(steal, physical(Action.TURNOVER, "blue", 100.0), studio_snapshot=payload)

    assert _coordinates(only(entries, wp.TURNOVER)) == (None, None, None, None)


def test_a_weak_shot_shares_both_places_with_its_save() -> None:
    placer = EventPlacer(25.0, studio_snapshot().event_definition_pairs)

    assert placer.reacting(wp.WEAK_SHOT_ON_GOAL, wp.SAVE, PLACE) == EventPlace(
        MIRRORED, PLACE.shot_location
    )


def test_events_without_a_pair_share_nothing() -> None:
    assert EventPlacer(25.0, []).reacting(wp.GOAL, wp.GOAL_CONCEDED, PLACE) == NO_PLACE


def test_a_place_that_each_team_saw_itself_is_never_replaced() -> None:
    steal = _at(physical(Action.STEAL, "white", 100.0), EventPlace((40.0, 20.0)))
    turnover = _at(physical(Action.TURNOVER, "blue", 100.0), EventPlace((55.0, 75.0)))

    entries = _seen(steal, turnover)

    assert _coordinates(only(entries, wp.STEAL))[:2] == (40.0, 20.0)
    assert _coordinates(only(entries, wp.TURNOVER))[:2] == (55.0, 75.0)


def test_nothing_is_made_up_without_a_report() -> None:
    entries = _seen(physical(Action.SHOT_SAVED, "white", 100.0), physical(Action.STEAL, "blue", 50))

    assert physical(Action.STEAL, "blue", 50).place == NO_PLACE
    assert {_coordinates(entry) for entry in entries} == {(None, None, None, None)}


def test_every_shot_of_the_catalog_may_have_a_place_on_the_shot_map() -> None:
    shots = {d.event_definition_id for d in studio_context().event_catalog if d.is_shot}

    assert {wp.GOAL, wp.GOAL_CONCEDED, wp.SHOT_ON_GOAL, wp.SAVE, wp.PENALTY_MISSED} <= shots
