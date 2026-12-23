"""The goals of the protocol tell which team defends which goal (#279)."""

from __future__ import annotations

from collections.abc import Sequence

import pytest

from tests.protocol_support import CLEAN_ROWS, Row
from tests.studio_analysis_support import (
    NOMINAL_SEC,
    film,
    periods_of,
    physical,
    protocol_of,
    studio_context,
    timeline_of,
    white_defends,
)
from video_analyzer.pass1.models import GoalSide
from video_analyzer.pipeline.orientation import OrientationSource
from video_analyzer.studio.aligned_match import AlignedMatch
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import PhysicalAction, PhysicalEvent
from video_analyzer.studio.protocol_aligner import align_protocol

PROFILE = studio_context().profile
HINT, LINEUP = OrientationSource.RUNTIME_HINT, OrientationSource.SPRINT_LINEUP
PROTOCOL, UNRESOLVED = OrientationSource.PROTOCOL_GOALS, OrientationSource.UNRESOLVED


def _film_goals(
    *extra: PhysicalEvent, rows: Sequence[Row] = CLEAN_ROWS, last_period_before_swap: int = 2
) -> PhysicalTimeline:
    """Return a match in which the white team defends the left goal in period 1."""
    timeline = timeline_of(film(rows), *extra)
    for event in timeline.events:
        if event.action == PhysicalAction.GOAL:
            is_swapped = event.candidate.period_number > last_period_before_swap
            is_right = (event.acting_color == "white") != is_swapped
            event.candidate.goal_side = "right" if is_right else "left"
    return timeline


def _align(timeline: PhysicalTimeline, rows: Sequence[Row] = CLEAN_ROWS) -> AlignedMatch:
    return align_protocol(protocol_of(rows), timeline, periods_of(film(rows)), NOMINAL_SEC, PROFILE)


@pytest.mark.parametrize(
    ("given", "source", "expected_source"),
    [
        (None, UNRESOLVED, PROTOCOL),
        ("left", LINEUP, LINEUP),
        ("left", HINT, HINT),
        ("right", LINEUP, PROTOCOL),
        ("right", HINT, PROTOCOL),
    ],
)
def test_the_goals_decide_which_goal_a_team_defends(
    given: GoalSide | None, source: OrientationSource, expected_source: OrientationSource
) -> None:
    timeline = _film_goals()
    timeline.orient(white_defends(given, source), PROFILE)

    match = _align(timeline)

    assert timeline.orientation.period1_defended_side == "left"
    assert timeline.orientation.source == expected_source
    assert {row.placement.value for row in match.rows} == {"matched"}
    assert all(row.event.team_doubt is None for row in match.rows)


@pytest.mark.parametrize(
    ("source", "origin"),
    [(HINT, "period1HomeDefendedSide says"), (LINEUP, "the line-ups at the swim-offs suggest")],
)
def test_a_wrong_side_is_reported(source: OrientationSource, origin: str) -> None:
    timeline = _film_goals()
    timeline.orient(white_defends("right", source), PROFILE)

    match = _align(timeline)

    assert match.warnings == [
        "ORIENTATION_CORRECTED: the goals of the protocol show that the team with the white caps "
        f"defends the left goal in period 1, and not the right one as {origin}."
    ]


def test_a_side_that_nobody_told_is_no_mistake() -> None:
    assert _align(_film_goals()).warnings == []


def test_actions_get_the_team_that_fits_the_corrected_side() -> None:
    unknown = physical(PhysicalAction.SHOT_MISSED, None, 200.0, goal_side="right")
    mistaken = physical(PhysicalAction.SHOT_MISSED, "blue", 230.0, goal_side="right")
    timeline = _film_goals(unknown, mistaken)
    timeline.orient(white_defends("right"), PROFILE)
    assert (unknown.acting_color, mistaken.team_doubt) == ("blue", None)

    _align(timeline)

    assert (unknown.acting_color, unknown.team_doubt) == (
        "white",
        "ACTING_TEAM_DERIVED_FROM_GOAL_SIDE",
    )
    assert (mistaken.acting_color, mistaken.team_doubt) == ("blue", "ACTING_TEAM_UNCERTAIN")
    assert mistaken.candidate.orientation_defended_side == "left"


def test_two_goals_are_not_enough_to_contradict_the_user() -> None:
    rows = (CLEAN_ROWS[1], CLEAN_ROWS[3])
    timeline = _film_goals(rows=rows)
    timeline.orient(white_defends("right"), PROFILE)

    match = _align(timeline, rows)

    assert len(match.rows) == 2
    assert timeline.orientation == white_defends("right")


def test_goals_that_contradict_each_other_prove_nothing() -> None:
    # These teams never changed ends, although the rules of the sport say so.
    timeline = _film_goals(last_period_before_swap=4)
    timeline.orient(white_defends("right"), PROFILE)

    _align(timeline)

    assert timeline.orientation == white_defends("right")


def test_goals_without_a_side_prove_nothing() -> None:
    timeline = timeline_of(film(CLEAN_ROWS))

    _align(timeline)

    assert not timeline.orientation.is_resolved
