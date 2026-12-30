"""Alignment of the paper protocol with the review video and the false goals of #236 (#279)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from tests.protocol_support import CLEAN_ROWS, lineup_id
from tests.studio_analysis_support import (
    NOMINAL_SEC,
    PACE,
    PERIOD_END,
    PERIOD_START,
    STOPPAGE_END,
    STOPPAGE_START,
    FilmedPeriod,
    anchor,
    film,
    match_periods,
    periods_of,
    physical,
    protocol_of,
    studio_context,
    timeline_of,
    white_defends,
)
from video_analyzer.pass1.period_segmenter import PERIOD_BOUNDARY_INFERRED
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.aligned_match import AlignedMatch, Placement
from video_analyzer.studio.match_clock import MatchPeriods, PeriodClock, PeriodSpan
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.period_pace import Knot, PeriodPace
from video_analyzer.studio.physical_actions import PhysicalAction, PhysicalEvent
from video_analyzer.studio.protocol_aligner import align_protocol
from video_analyzer.studio.protocol_models import ProtocolParseResponse, ProtocolUnplacedRosterHint

PROFILE = studio_context().profile
Action = PhysicalAction

GOALS = ((1, "7:00", "white", 2, "Г"), (1, "5:00", "blue", 9, "Г"), (1, "2:00", "white", 5, "Г"))


def _align(
    protocol: ProtocolParseResponse, timeline: PhysicalTimeline, periods: MatchPeriods
) -> AlignedMatch:
    return align_protocol(protocol, timeline, periods, NOMINAL_SEC, PROFILE)


def _times(match: AlignedMatch) -> list[float | None]:
    return [row.video_time_sec for row in match.rows]


def _kinds(match: AlignedMatch) -> list[str]:
    return [row.placement.value for row in match.rows]


# --------------------------------------------------------------------- pace


def _pace(span: PeriodSpan, *stoppages: tuple[float, float], **values: Any) -> PeriodPace:
    clock = PeriodClock(span.start_sec, span.end_sec, stoppages)
    return PeriodPace(span, clock, NOMINAL_SEC, **({"sees_start": True, "sees_end": True} | values))


def test_pace_places_a_time_between_two_known_moments() -> None:
    pace = _pace(PeriodSpan(1, 0.0, 616.0), (240.0, 280.0))

    assert pace.rate == pytest.approx(1.2)
    # 300 clean seconds are 360 s of play, plus the stoppage of 40 s.
    assert pace.locate(300.0) == pytest.approx(400.0)
    # Between two known moments the pace may differ from the one of the period.
    assert pace.locate(150.0, Knot(100.0, 100.0), Knot(200.0, 200.0)) == pytest.approx(150.0)


def test_pace_returns_either_side_of_a_stoppage() -> None:
    pace = _pace(PeriodSpan(1, 0.0, 616.0), (240.0, 280.0))

    assert pace.locate(200.0) == pytest.approx(240.0)
    assert pace.locate(200.0, after_stoppage=True) == pytest.approx(280.0)


def test_pace_knows_what_a_short_recording_does_not_show() -> None:
    late = _pace(PeriodSpan(1, 0.0, 300.0), sees_start=False)
    early = _pace(PeriodSpan(1, 0.0, 300.0), sees_end=False)

    assert late.locate(100.0) is None
    assert late.locate(400.0) == pytest.approx(300.0 - 80.0 * 1.2)
    assert early.locate(200.0) == pytest.approx(240.0)
    assert early.locate(400.0) is None
    # The pace is only an estimate, so a row just behind the edge is taken for the edge.
    assert early.locate(260.0) == pytest.approx(300.0)


def test_pace_works_with_the_moments_it_knows() -> None:
    pace = _pace(PeriodSpan(1, 0.0, 300.0), sees_start=False, sees_end=False)
    known = Knot(200.0, 240.0)

    # Without any known moment the recording is taken for the start of the period.
    assert pace.locate(100.0) == pytest.approx(100.0 * pace.rate)
    assert pace.locate(180.0, right=known) == pytest.approx(240.0 - 20.0 * pace.rate)
    assert pace.locate(220.0, known) == pytest.approx(240.0 + 20.0 * pace.rate)
    # Two rows of the same clean time leave no room between them.
    assert pace.locate(200.0, known, Knot(200.0, 250.0)) == pytest.approx(240.0)


def test_pace_assumes_missing_footage_at_the_joins() -> None:
    # The camera was off for 240 s of play between the two recordings.
    span = PeriodSpan(1, 0.0, 336.0, joins_sec=(120.0,))
    pace = _pace(span)

    assert pace.locate(50.0) == pytest.approx(60.0)
    assert pace.locate(200.0) is None
    assert pace.locate(400.0) == pytest.approx(336.0 - 80.0 * 1.2)


def test_pace_measures_missing_footage_at_the_pace_of_the_period() -> None:
    # 180 clean seconds take 216 s of play here, but only 196 s of it were filmed.
    left, right = Knot(60.0, 72.0), Knot(240.0, 268.0)
    pace = _pace(PeriodSpan(1, 0.0, 556.0, joins_sec=(120.0,)), known=[left, right])

    assert pace.rate == pytest.approx(1.2)
    times = [pace.locate(clean, left, right) for clean in (99.0, 101.0, 110.0, 116.0, 118.0, 150.0)]
    assert times == pytest.approx([118.8, None, None, None, 121.6, 160.0])


@pytest.mark.parametrize(
    ("pace_of_play", "expected"),
    [pytest.param(1.2, 132.0, id="usual play"), pytest.param(1.05, 115.5, id="fewer stoppages")],
)
def test_pace_goes_on_at_a_join_without_missing_footage(
    pace_of_play: float, expected: float
) -> None:
    left, right = (Knot(clean, clean * pace_of_play) for clean in (60.0, 240.0))
    span = PeriodSpan(1, 0.0, NOMINAL_SEC * pace_of_play, joins_sec=(120.0,))

    pace = _pace(span, known=[left, right])

    assert pace.locate(110.0, left, right) == pytest.approx(expected)


# --------------------------------------------------------------------- matching


@pytest.mark.parametrize("lead_sec", [0.0, 90.0])
def test_rows_seen_in_the_video_take_its_times(lead_sec: float) -> None:
    filmed = film(CLEAN_ROWS, lead_sec)

    match = _align(protocol_of(CLEAN_ROWS), timeline_of(filmed), periods_of(filmed, lead_sec))

    rows = [(row, period.time_of(i)) for period in filmed for i, row in enumerate(period.rows)]
    expected = [
        # The whistle of a timeout or a penalty foul comes half a second after the action.
        round(time + 0.5, 3) if row[4] in ("П", "ТА") else time
        for row, time in rows
        if row[4] != "ЖК"
    ]
    assert _times(match) == expected
    assert set(_kinds(match)) == {"matched"}
    assert match.events == []
    assert (match.dropped_false_goals, match.pruned_goal_stoppages) == (0, 0)
    assert match.warnings == []


@pytest.mark.parametrize("reason", [StoppageReason.GOAL, None])
def test_a_false_goal_and_its_stoppage_disappear(reason: StoppageReason | None) -> None:
    (period,) = film(GOALS)
    false_goal = physical(Action.GOAL, "blue", 400.0)
    timeline = timeline_of([period], false_goal)
    timeline.anchors += [anchor(400.8, STOPPAGE_START, 1, reason), anchor(414.0, STOPPAGE_END)]

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert _times(match) == [period.time_of(i) for i in range(3)]
    assert match.events == []
    assert match.dropped_false_goals == 1
    assert match.pruned_goal_stoppages == 1
    assert [a.video_time_sec for a in match.anchors] == [a.video_time_sec for a in period.anchors()]
    assert any("Dropped GOAL by blue at 400.0s" in warning for warning in match.warnings)


def test_an_unexplained_stoppage_stays_if_nobody_saw_a_goal() -> None:
    (period,) = film(GOALS)
    timeline = timeline_of([period])
    timeline.anchors += [anchor(400.8, STOPPAGE_START), anchor(414.0, STOPPAGE_END)]

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert match.pruned_goal_stoppages == 0
    assert len(match.anchors) == len(period.anchors()) + 2


def test_a_missed_goal_gets_the_time_between_its_neighbors() -> None:
    (period,) = film(GOALS)

    match = _align(protocol_of(GOALS), timeline_of([period], without=[1]), periods_of([period]))

    # The whistle of the goal was heard, so the time is close; the ball release was not seen.
    assert _kinds(match) == ["matched", "interpolated", "matched"]
    assert match.rows[1].video_time_sec == pytest.approx(period.time_of(1), abs=1.0)


def test_a_goal_without_any_trace_is_interpolated_in_play_time() -> None:
    (period,) = film(GOALS)
    timeline = timeline_of([period], without=[1])
    whistle = period.time_of(1) + 0.5
    timeline.anchors = [
        a for a in timeline.anchors if a.video_time_sec not in (whistle, whistle + 40.0)
    ]

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert _kinds(match) == ["matched", "interpolated", "matched"]
    # The unseen stoppage of 40 s counts as play time.
    assert match.rows[1].video_time_sec == pytest.approx(period.time_of(1), abs=20.0)


def test_a_goal_of_the_other_team_is_not_the_goal_of_the_protocol() -> None:
    rows = ((1, "4:00", "white", 2, "Г"),)
    timeline = PhysicalTimeline(
        events=[physical(Action.GOAL, "blue", 288.0)],
        anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)],
    )

    match = _align(protocol_of(rows), timeline, match_periods((1, 576.0)))

    assert _kinds(match) == ["interpolated"]
    assert match.rows[0].event is None
    assert match.dropped_false_goals == 1


def test_a_goal_with_the_wrong_team_helps_to_estimate_its_row() -> None:
    (period,) = film(GOALS)
    mistaken = physical(Action.GOAL, "white", period.time_of(1))
    timeline = timeline_of([period], mistaken, without=[1])

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert _times(match) == [period.time_of(i) for i in range(3)]
    assert _kinds(match) == ["matched", "interpolated", "matched"]


def test_a_goal_with_the_wrong_team_is_not_called_false() -> None:
    (period,) = film(GOALS)
    mistaken = physical(Action.GOAL, "white", period.time_of(1))
    timeline = timeline_of([period], mistaken, without=[1])

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert match.misread_goals == [mistaken]
    assert (match.dropped_false_goals, match.pruned_goal_stoppages) == (0, 0)
    assert len(match.anchors) == len(period.anchors())
    assert any("for a goal of the other team" in warning for warning in match.warnings)


@pytest.mark.parametrize("delay_sec", [60.0, 150.0, 240.0])
def test_a_long_delay_that_nobody_announced_does_not_drop_a_goal(delay_sec: float) -> None:
    (period,) = film(GOALS)
    timeline = timeline_of([period])
    border = period.time_of(1) - 30.0
    for thing in (*(event.candidate for event in timeline.events), *timeline.anchors):
        if thing.video_time_sec > border:
            thing.video_time_sec += delay_sec

    match = _align(protocol_of(GOALS), timeline, match_periods((1, period.end_sec + delay_sec)))

    expected = [period.time_of(0), *(period.time_of(i) + delay_sec for i in (1, 2))]
    assert _times(match) == expected
    assert set(_kinds(match)) == {"matched"}
    assert (match.dropped_false_goals, match.pruned_goal_stoppages) == (0, 0)


def _align_with_one_stoppage(
    rows: Sequence[Any], events: Sequence[PhysicalEvent], start_sec: float, end_sec: float
) -> AlignedMatch:
    """Align a period of 700 s in which play stopped once for a goal."""
    anchors = [
        anchor(0.0, PERIOD_START),
        anchor(start_sec, STOPPAGE_START, 1, StoppageReason.GOAL),
        anchor(end_sec, STOPPAGE_END),
        anchor(700.0, PERIOD_END),
    ]
    timeline = PhysicalTimeline(events=list(events), anchors=anchors)
    return _align(protocol_of(rows), timeline, match_periods((1, 700.0)))


def test_the_clock_is_improved_until_the_matched_rows_fit_it() -> None:
    # The first two readings of this period contradict their own clocks.
    rows = ((1, "6:00", "white", 2, "В"), (1, "5:40", "blue", 9, "Г"), (1, "3:40", "white", 5, "В"))
    fouls = [physical(Action.EXCLUSION, "white", time_sec) for time_sec in (190.0, 480.0)]

    match = _align_with_one_stoppage(rows, fouls, 350.5, 440.0)

    assert _kinds(match) == ["interpolated", "interpolated", "matched"]
    assert match.rows[2].event is fouls[1]
    assert match.pruned_goal_stoppages == 1
    times = [time_sec or 0.0 for time_sec in _times(match)]
    assert times == sorted(times)


def test_rows_are_only_estimated_when_no_reading_fits_its_clock() -> None:
    # With the goal the stoppage is real, without it is not, and neither explains the period.
    rows = ((1, "2:50", "blue", 2, "Г"), (1, "2:00", "white", 9, "В"), (1, "1:30", "blue", 5, "Г"))
    events = [
        physical(Action.EXCLUSION, "white", 70.0),
        *(physical(Action.EXCLUSION, "blue", time_sec) for time_sec in (460.0, 520.0)),
        physical(Action.GOAL, "blue", 580.0),
    ]

    match = _align_with_one_stoppage(rows, events, 490.5, 580.5)

    assert _kinds(match) == ["interpolated"] * 3
    assert [row.event for row in match.rows] == [None] * 3
    assert match.pruned_goal_stoppages == 0
    assert [item.video_time_sec for item in match.anchors] == [0.0, 490.5, 580.5, 700.0]
    times = [time_sec or 0.0 for time_sec in _times(match)]
    assert times == sorted(times)
    assert 0.0 < times[0] < times[-1] < 700.0


def test_goals_that_are_too_close_for_the_clean_time_never_match_together() -> None:
    rows = ((1, "6:00", "white", 2, "Г"), (1, "4:00", "white", 5, "Г"))
    (period,) = film(rows)
    too_early = physical(Action.GOAL, "white", period.time_of(0) + 60.0)
    timeline = timeline_of([period], too_early, without=[1])
    timeline.anchors += [
        anchor(too_early.video_time_sec + 0.5, STOPPAGE_START, 1, StoppageReason.GOAL),
        anchor(too_early.video_time_sec + 30.5, STOPPAGE_END),
    ]

    match = _align(protocol_of(rows), timeline, periods_of([period]))

    assert match.rows[0].video_time_sec == period.time_of(0)
    assert too_early not in [row.event for row in match.rows]


def test_mistaken_teams_do_not_shift_the_goals_of_a_period() -> None:
    # What Gemini saw in the third period of a real match: all goals, but often the wrong team.
    rows = (
        (3, "5:39", "white", 14, "Г"),
        (3, "5:19", "blue", 7, "Г"),
        (3, "4:35", "white", 14, "Г"),
        (3, "0:48", "white", 14, "Г"),
    )
    reported = [
        (178.0, "blue", "left"),
        (223.5, "white", "right"),
        (285.0, "blue", "left"),
        (548.5, "white", "left"),
    ]
    events = [
        physical(Action.GOAL, color, time_sec, 3, goal_side=side)
        for time_sec, color, side in reported
    ]
    stoppages = [(178.0, 203.0), (285.5, 293.0), (549.0, 559.0)]
    anchors = [
        anchor(13.5, PERIOD_START, 3),
        *(anchor(start, STOPPAGE_START, 3, StoppageReason.GOAL) for start, _ in stoppages),
        *(anchor(end, STOPPAGE_END, 3) for _, end in stoppages),
        anchor(624.0, PERIOD_END, 3),
    ]
    timeline = PhysicalTimeline(events, sorted(anchors, key=lambda a: a.video_time_sec))
    timeline.orient(white_defends("left"), PROFILE)

    match = _align(protocol_of(rows), timeline, match_periods((3, 631.75)))

    assert _times(match) == [time_sec for time_sec, *_ in reported]
    assert set(_kinds(match)) == {"matched"}
    assert (match.dropped_false_goals, match.pruned_goal_stoppages) == (0, 0)


def test_an_early_false_goal_does_not_take_the_place_of_a_late_one() -> None:
    rows = ((1, "1:00", "white", 2, "Г"),)
    timeline = PhysicalTimeline(
        events=[physical(Action.GOAL, "white", 120.0)],
        anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)],
    )

    match = _align(protocol_of(rows), timeline, match_periods((1, 576.0)))

    assert match.rows[0].video_time_sec == pytest.approx(420.0 * PACE)
    assert match.dropped_false_goals == 1


def test_an_unknown_or_uncertain_team_still_matches() -> None:
    (period,) = film(GOALS)
    unknown = physical(Action.GOAL, None, period.time_of(0))
    disputed = physical(Action.GOAL, "white", period.time_of(1))
    disputed.is_team_disputed = True
    timeline = timeline_of([period], unknown, disputed, without=[0, 1])

    match = _align(protocol_of(GOALS), timeline, periods_of([period]))

    assert _kinds(match) == ["matched"] * 3
    assert match.dropped_false_goals == 0


def test_an_own_goal_is_the_goal_of_the_other_team() -> None:
    (period,) = film(GOALS)
    own_goal = physical(Action.OWN_GOAL, "white", period.time_of(1))

    match = _align(
        protocol_of(GOALS), timeline_of([period], own_goal, without=[1]), periods_of([period])
    )

    assert _kinds(match) == ["matched"] * 3
    assert match.rows[1].cap_color == "blue"


def test_two_exclusions_of_one_moment_match_in_any_order() -> None:
    rows = ((1, "4:00", "blue", 7, "В"), (1, "4:00", "white", 6, "В"))
    timeline = PhysicalTimeline(
        events=[
            physical(Action.EXCLUSION, "white", 288.0),
            physical(Action.EXCLUSION, "blue", 290.0),
        ],
        anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)],
    )

    match = _align(protocol_of(rows), timeline, match_periods((1, 576.0)))

    assert _times(match) == [290.0, 288.0]


def _at_one_moment(rows: Sequence[Any], *seen: PhysicalEvent) -> AlignedMatch:
    """Align rows and observations of one moment in the middle of a period."""
    timeline = PhysicalTimeline(
        events=list(seen), anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)]
    )
    return _align(protocol_of(rows), timeline, match_periods((1, 576.0)))


def test_an_observation_never_stands_for_two_rows() -> None:
    white, blue = (physical(Action.EXCLUSION, color, 288.0) for color in ("white", "blue"))
    rows = [
        (1, "4:00", "white", 6, "В"),
        (1, "4:00", "blue", 7, "В"),
        (1, "4:00", "white", 8, "В"),
    ]

    match = _at_one_moment(rows, white, blue)

    observed = [row.event for row in match.rows if row.event is not None]
    assert len(observed) == 2
    assert {id(event) for event in observed} == {id(white), id(blue)}
    assert match.rows[1].event is blue
    assert sorted(_kinds(match)) == ["interpolated", "matched", "matched"]
    assert _times(match) == pytest.approx([288.0] * 3)


def test_two_observations_of_one_moment_stand_for_two_rows() -> None:
    first, second = (physical(Action.EXCLUSION, "white", 288.0) for _ in range(2))
    rows = [(1, "4:00", "white", 6, "В"), (1, "4:00", "white", 8, "В")]

    match = _at_one_moment(rows, first, second)

    assert _kinds(match) == ["matched", "matched"]
    assert {id(row.event) for row in match.rows} == {id(first), id(second)}


def test_a_weak_match_does_not_take_an_observation_from_its_own_row() -> None:
    white = physical(Action.EXCLUSION, "white", 288.0)
    blue = physical(Action.RED_CARD, "blue", 288.0)
    rows = [
        (1, "4:00", "blue", 7, "В"),
        (1, "4:00", "blue", 9, "ВЗ"),
        (1, "4:00", "white", 6, "В"),
    ]

    # The white exclusion would also fit the first row a little, as a mistaken team.
    match = _at_one_moment(rows, white, blue)

    assert [row.event for row in match.rows] == [None, blue, white]


@pytest.mark.parametrize(
    ("code", "action"),
    [
        ("НР", Action.PENALTY_MISSED),
        ("НР", Action.SHOT_SAVED),
        ("ВЗ", Action.EXCLUSION),
        ("ЧК", Action.RED_CARD),
    ],
)
def test_similar_actions_match(code: str, action: PhysicalAction) -> None:
    timeline = PhysicalTimeline(
        events=[physical(action, "blue", 288.0)],
        anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)],
    )

    match = _align(
        protocol_of(((1, "4:00", "blue", 7, code),)), timeline, match_periods((1, 576.0))
    )

    assert _kinds(match) == ["matched"]
    assert match.events == []


def test_an_unseen_penalty_throw_follows_the_stoppage_of_the_foul() -> None:
    rows = ((1, "4:00", "white", 6, "П"), (1, "4:00", "blue", 8, "НР"))
    (period,) = film(rows)

    match = _align(protocol_of(rows), timeline_of([period], without=[1]), periods_of([period]))

    assert _times(match) == [288.5, 318.5]
    assert _kinds(match) == ["matched", "interpolated"]


def test_a_goal_stoppage_at_a_timeout_becomes_a_timeout_stoppage() -> None:
    rows = ((1, "4:00", "white", None, "ТА"),)
    (period,) = film(rows)
    timeline = timeline_of([period])
    timeline.anchors[1].stoppage_reason = StoppageReason.GOAL

    match = _align(protocol_of(rows), timeline, periods_of([period]))

    assert match.anchors[1].stoppage_reason == StoppageReason.TIMEOUT
    assert timeline.anchors[1].stoppage_reason == StoppageReason.GOAL
    assert match.pruned_goal_stoppages == 0


@pytest.mark.parametrize("reason", [StoppageReason.GOAL, None])
def test_a_timeout_that_was_taken_for_a_goal_is_found(reason: StoppageReason | None) -> None:
    rows = (GOALS[0], (1, "4:00", "white", None, "ТА"), GOALS[2])
    (period,) = film(rows)
    whistle_sec = round(period.time_of(1) + 0.5, 3)
    false_goal = physical(Action.GOAL, "blue", whistle_sec - 4.0)
    timeline = timeline_of([period], false_goal, without=[1])
    for item in timeline.anchors:
        if item.stoppage_reason == StoppageReason.TIMEOUT:
            item.stoppage_reason = reason

    match = _align(protocol_of(rows), timeline, periods_of([period]))

    # Another whistle may be meant, so the reviewer still has to check the time.
    assert _kinds(match) == ["matched", "interpolated", "matched"]
    assert match.rows[1].video_time_sec == whistle_sec
    assert (match.dropped_false_goals, match.pruned_goal_stoppages) == (1, 0)
    reasons = {a.video_time_sec: a.stoppage_reason for a in match.anchors}
    assert reasons[whistle_sec] == StoppageReason.TIMEOUT


def test_an_unseen_timeout_does_not_take_the_whistle_of_a_goal() -> None:
    rows = ((1, "4:00", "white", 2, "Г"), (1, "3:55", "white", None, "ТА"))
    (goal,) = film(rows[:1])

    match = _align(protocol_of(rows), timeline_of([goal]), periods_of([goal]))

    assert _kinds(match) == ["matched", "interpolated"]
    # Play has to go on after the goal before anybody can take a timeout.
    assert match.rows[1].video_time_sec > goal.anchors()[2].video_time_sec


def test_a_timeout_is_known_by_its_whistle_alone() -> None:
    rows = ((1, "4:00", "white", None, "ТА"),)
    (period,) = film(rows)

    match = _align(protocol_of(rows), timeline_of([period], without=[0]), periods_of([period]))

    assert _times(match) == [288.5]
    assert _kinds(match) == ["matched"]


# --------------------------------------------------------------------- coverage


def _inferred(time_sec: float, kind: Any, period: int = 1) -> Any:
    return anchor(time_sec, kind, period, evidence=PERIOD_BOUNDARY_INFERRED)


def test_rows_after_the_end_of_the_recording_have_no_video_time() -> None:
    (period,) = film(GOALS)
    timeline = PhysicalTimeline(
        events=[e for e in period.events() if e.video_time_sec < 300.0],
        anchors=[
            *[a for a in period.anchors() if a.video_time_sec < 300.0],
            _inferred(320.0, PERIOD_END),
        ],
    )

    match = _align(protocol_of(GOALS), timeline, match_periods((1, 320.0)))

    assert _kinds(match) == ["matched", "matched", "outside"]
    assert match.rows[2].video_time_sec is None


def test_rows_before_a_late_recording_have_no_video_time() -> None:
    (period,) = film(GOALS)
    shift = 200.0
    timeline = PhysicalTimeline(
        events=[
            physical(e.action, e.acting_color, e.video_time_sec - shift)
            for e in period.events()
            if e.video_time_sec > shift
        ],
        anchors=[
            _inferred(0.0, PERIOD_START),
            *[
                anchor(a.video_time_sec - shift, a.type, 1, a.stoppage_reason)
                for a in period.anchors()
                if a.video_time_sec > shift
            ],
        ],
    )

    match = _align(protocol_of(GOALS), timeline, match_periods((1, period.end_sec - shift)))

    assert _kinds(match) == ["outside", "matched", "matched"]


def test_a_period_without_a_recording_is_outside() -> None:
    first, second, *_ = film(CLEAN_ROWS)
    rows = protocol_of(CLEAN_ROWS)

    match = _align(rows, timeline_of([first, second]), periods_of([first, second]))

    by_period = {(row.row.period_number, row.placement) for row in match.rows}
    assert by_period == {
        (1, Placement.MATCHED),
        (2, Placement.MATCHED),
        (3, Placement.OUTSIDE),
        (4, Placement.OUTSIDE),
    }
    assert match.count(Placement.OUTSIDE) == 8


def test_a_period_filmed_in_two_parts() -> None:
    rows = (
        (1, "7:30", "white", 2, "Г"),
        (1, "4:00", "blue", 9, "Г"),
        (1, "0:30", "white", 5, "Г"),
    )
    (period,) = film(rows)
    # The camera was off from 150 s to 450 s, so the second goal is lost.
    cut = 300.0
    timeline = PhysicalTimeline(
        events=[
            period.events()[0],
            physical(Action.GOAL, "white", period.time_of(2) - cut),
        ],
        anchors=[
            *period.anchors()[:3],
            anchor(period.time_of(2) + 0.5 - cut, STOPPAGE_START, 1, StoppageReason.GOAL),
            anchor(period.time_of(2) + 40.5 - cut, STOPPAGE_END),
            anchor(period.end_sec - cut, PERIOD_END),
        ],
    )
    periods = match_periods((1, 150.0), (1, period.end_sec - cut - 150.0))

    match = _align(protocol_of(rows), timeline, periods)

    assert _kinds(match) == ["matched", "outside", "matched"]


# --------------------------------------------------------------------- illegible rows and hints


def _with_row(protocol: ProtocolParseResponse, index: int, **values: Any) -> ProtocolParseResponse:
    events = list(protocol.events)
    events[index] = events[index].model_copy(update=values)
    return protocol.model_copy(update={"events": events})


def test_a_row_without_a_clock_lies_between_its_neighbors() -> None:
    (period,) = film(GOALS)
    protocol = _with_row(
        protocol_of(GOALS), 1, clock=None, clock_seconds=None, normalized_match_time_sec=None
    )

    match = _align(protocol, timeline_of([period]), periods_of([period]))

    assert _times(match) == [period.time_of(i) for i in range(3)]


def test_a_row_without_a_cap_color_takes_the_team_from_the_video() -> None:
    (period,) = film(GOALS)
    protocol = _with_row(protocol_of(GOALS), 1, cap_color=None, team_side=None)

    match = _align(protocol, timeline_of([period]), periods_of([period]))

    assert match.rows[1].cap_color == "blue"


def test_the_goal_tells_the_team_of_a_row_better_than_the_reported_color() -> None:
    (period,) = film(GOALS)
    goal = physical(Action.GOAL, "white", period.time_of(1), goal_side="left")
    timeline = timeline_of([period], goal, without=[1])
    timeline.orient(white_defends("left"), PROFILE)
    protocol = _with_row(protocol_of(GOALS), 1, cap_color=None, team_side=None)

    match = _align(protocol, timeline, periods_of([period]))

    assert match.rows[1].event is goal
    assert match.rows[1].cap_color == "blue"


def test_unclear_rows_are_reported_and_unknown_actions_left_out() -> None:
    (period,) = film(GOALS)
    protocol = _with_row(
        _with_row(protocol_of(GOALS), 0, needs_review=True, issue_codes=["CAP_NOT_IN_LINEUP"]),
        1,
        action_code="UNKNOWN",
        mapped_event_definition_id=None,
    )

    match = _align(protocol, timeline_of([period]), periods_of([period]))

    assert len(match.rows) == 2
    assert match.warnings[:2] == [
        "Protocol row 1 (period 1, clock 7:00, action Г) needs a review: CAP_NOT_IN_LINEUP.",
        "Protocol row 2 (period 1, clock 5:00, action UNKNOWN) needs a review: "
        "the action is not known.",
    ]


def _hint(kind: str, color: str = "blue") -> ProtocolUnplacedRosterHint:
    return ProtocolUnplacedRosterHint(
        team_side="guest" if color == "blue" else "home",
        cap_color=color,
        cap_number=7,
        match_lineup_id=lineup_id(2, 7),
        kind=kind,
        count=1,
        reason="roster mark without a row",
    )


@pytest.mark.parametrize(
    ("kind", "action"),
    [
        ("exclusion", Action.EXCLUSION),
        ("penalty", Action.PENALTY_FOUL),
        ("disqualification", Action.RED_CARD),
        ("foul", Action.EXCLUSION),
    ],
)
def test_a_foul_that_a_roster_mark_explains_is_kept(kind: str, action: PhysicalAction) -> None:
    (period,) = film(GOALS)
    foul = physical(action, "blue", 300.0)

    match = _align(
        protocol_of(GOALS, hints=[_hint(kind)]), timeline_of([period], foul), periods_of([period])
    )

    assert match.events == [foul]
    assert foul.hinted_lineup_ids == [lineup_id(2, 7)]
    assert foul.candidate.review_reasons == ["MATCHES_UNPLACED_ROSTER_HINT"]
    assert foul.candidate.needs_review
    assert match.dropped_events == 0


def test_a_foul_of_the_other_team_only_helps_to_estimate_a_row() -> None:
    rows = ((1, "4:00", "white", 6, "В"),)
    mark = _hint("exclusion")
    timeline = PhysicalTimeline(
        events=[physical(Action.EXCLUSION, "blue", 296.0)],
        anchors=[anchor(0.0, PERIOD_START), anchor(576.0, PERIOD_END)],
    )

    match = _align(protocol_of(rows, hints=[mark]), timeline, match_periods((1, 576.0)))

    assert (_kinds(match), _times(match)) == (["interpolated"], [296.0])
    # The roster mark of the other team explains the foul better.
    assert match.rows[0].event is None
    assert [event.hinted_lineup_ids for event in match.events] == [[mark.match_lineup_id]]


def test_a_foul_without_a_row_or_a_mark_is_dropped() -> None:
    (period,) = film(GOALS)
    fouls = [physical(Action.EXCLUSION, "white", 300.0), physical(Action.PENALTY_FOUL, "blue", 310)]
    steal = physical(Action.STEAL, "white", 305.0)

    match = _align(
        protocol_of(GOALS, hints=[_hint("exclusion")]),
        timeline_of([period], *fouls, steal),
        periods_of([period]),
    )

    assert match.events == [steal]
    assert match.dropped_events == 2


def test_a_clean_sheet_leaves_no_goal() -> None:
    timeline = PhysicalTimeline(
        events=[physical(Action.GOAL, "white", 100.0)],
        anchors=[
            anchor(0.0, PERIOD_START),
            anchor(100.5, STOPPAGE_START, 1, StoppageReason.GOAL),
            anchor(112.0, STOPPAGE_END),
            anchor(576.0, PERIOD_END),
        ],
    )

    match = _align(protocol_of(()), timeline, match_periods((1, 576.0)))

    assert match.rows == []
    assert match.events == []
    assert [a.type for a in match.anchors] == [PERIOD_START, PERIOD_END]


# --------------------------------------------------------------------- whole matches with noise


@pytest.mark.parametrize("seed", range(12))
def test_noisy_observations_still_align(seed: int) -> None:
    import random

    rng = random.Random(seed)
    filmed = [
        FilmedPeriod(p.number, p.rows, p.start_sec, pace=rng.uniform(1.05, 1.45))
        for p in film(CLEAN_ROWS)
    ]
    start = 0.0
    for period in filmed:
        period.start_sec = start
        start = period.end_sec
    truth = {
        (period.number, index): period.time_of(index)
        for period in filmed
        for index in range(len(period.rows))
    }
    timeline = timeline_of(filmed)
    # A third of the actions is missed and a few false goals are added.
    timeline.events = [e for e in timeline.events if rng.random() > 0.33]
    for period in filmed:
        false_goal_sec = rng.uniform(period.start_sec + 20, period.end_sec - 20)
        timeline.events.append(
            physical(Action.GOAL, rng.choice(["white", "blue"]), false_goal_sec, period.number)
        )
    timeline.events.sort(key=lambda event: event.video_time_sec)

    match = _align(protocol_of(CLEAN_ROWS), timeline, periods_of(filmed))

    placed = [
        (row, truth[number, index])
        for number in (1, 2, 3, 4)
        for row, index in zip(
            [r for r in match.rows if r.row.period_number == number],
            [i for i, raw in enumerate(filmed[number - 1].rows) if raw[4] != "ЖК"],
            strict=True,
        )
    ]
    errors = [abs((row.video_time_sec or 0.0) - time) for row, time in placed]
    assert match.count(Placement.OUTSIDE) == 0
    assert max(errors) < 45.0
    assert sorted(errors)[len(errors) // 2] <= 0.6
