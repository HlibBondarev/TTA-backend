"""What the model reported for a real match, against the protocol and the recording (#285).

The times are those of a finished analysis. The goals of periods 2 and 4 were checked in the
recording: two real goals had been dropped there, and one chunk had written its minutes without a
colon (see ``restore_minute_offsets``).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pytest

from tests.studio_analysis_support import (
    NOMINAL_SEC,
    PERIOD_END,
    PERIOD_START,
    STOPPAGE_END,
    STOPPAGE_START,
    anchor,
    match_periods,
    physical,
    protocol_of,
    studio_context,
)
from video_analyzer.pass1.period_segmenter import PERIOD_BOUNDARY_INFERRED
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.aligned_match import AlignedMatch
from video_analyzer.studio.goal_stoppages import GOAL_STOPPAGE_END_INFERRED
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import PhysicalAction as Action
from video_analyzer.studio.protocol_aligner import align_protocol

PROFILE = studio_context().profile
GOAL_CODE = "Г"
# The refinement of the anchors doubts the end of a stoppage that is this short.
SUSPECT_SEC = 15.0


@dataclass(frozen=True)
class Reported:
    """One period of the match; all times count from the start of its recording."""

    duration_sec: float
    start_sec: float
    end_sec: float
    rows: tuple[tuple[str, str, int | None, str], ...]
    goals: tuple[tuple[float, str], ...]
    stoppages: tuple[tuple[float, float], ...]
    # Video time of every goal of the protocol; ``None`` if it was not recorded.
    truth: tuple[float | None, ...]
    exclusions: tuple[tuple[float, str], ...] = ()
    # Goal whistle after which the recording ended.
    last_whistle_sec: float | None = None
    sees_end: bool = True
    false_goals: int = 0
    false_stoppages: tuple[float, ...] = field(default=())


SECOND = Reported(
    duration_sec=655.0,
    start_sec=5.3,
    end_sec=655.0,
    rows=(
        ("6:45", "white", 15, "Г"),
        ("5:53", "blue", 10, "В"),
        ("5:06", "blue", 2, "П"),
        ("5:06", "white", 9, "Г"),
        ("4:34", "blue", 12, "В"),
        ("4:22", "white", 5, "Г"),
        ("3:17", "white", 11, "В"),
        ("3:12", "blue", 11, "Г"),
        ("2:28", "blue", 15, "Г"),
        ("2:06", "blue", 8, "В"),
        ("1:25", "white", 10, "В"),
        ("1:11", "blue", 10, "Г"),
        ("0:04", "blue", 11, "В"),
        ("0:02", "white", 14, "Г"),
    ),
    goals=(
        (81.3, "white"),
        # The foul before the penalty goal, and a shot over the goal.
        (223.3, "white"),
        (245.3, "white"),
        (353.8, "white"),
        (459.3, "blue"),
        (537.55, "blue"),
        (599.0, "white"),
        (647.8, "blue"),
    ),
    stoppages=(
        (82.8, 104.3),
        (246.3, 256.8),
        (354.55, 388.8),
        (460.8, 485.8),
        (538.3, 564.55),
        (600.3, 611.8),
    ),
    truth=(81.3, 245.3, 353.8, 459.3, 537.55, 647.8, None),
    exclusions=((318.05, "blue"),),
    last_whistle_sec=649.3,
    sees_end=False,
    false_goals=2,
    false_stoppages=(600.3,),
)

FOURTH = Reported(
    duration_sec=859.3,
    start_sec=8.6,
    end_sec=855.6,
    rows=(
        ("7:14", "blue", 8, "П"),
        ("7:14", "white", 3, "Г"),
        ("6:48", "blue", 11, "Г"),
        ("6:33", "blue", 7, "В"),
        ("6:23", "white", 9, "Г"),
        ("6:08", "blue", 12, "В"),
        ("5:57", "white", 12, "Г"),
        ("5:47", "white", 11, "В"),
        ("5:30", "blue", 6, "В"),
        ("3:20", "blue", 12, "Г"),
        ("2:15", "blue", 10, "П"),
        ("2:15", "white", 14, "НР"),
        ("2:01", "white", 3, "В"),
        ("2:01", "blue", None, "ТА"),
        ("1:23", "white", 9, "Г"),
        ("1:02", "white", 14, "В"),
        ("0:24", "blue", 12, "Г"),
    ),
    goals=(
        (77.6, "white"),
        (125.35, "blue"),
        (179.1, "white"),
        (244.6, "white"),
        (449.1, "blue"),
        # A shot past the goal; nobody noticed the penalty and the timeout after it.
        (541.35, "blue"),
        (700.35, "white"),
        (803.35, "blue"),
    ),
    stoppages=(
        (78.6, 94.1),
        (126.6, 141.1),
        (180.1, 192.1),
        (247.1, 285.6),
        (450.6, 471.1),
        (701.1, 742.6),
        (804.6, 828.1),
    ),
    truth=(77.6, 125.35, 179.1, 244.6, 449.1, 700.35, 803.35),
    false_goals=1,
)


def _periods(number: int, reported: Reported) -> MatchPeriods:
    return match_periods((number, reported.duration_sec))


def _timeline(number: int, reported: Reported) -> PhysicalTimeline:
    events = [
        *(physical(Action.GOAL, color, t, number) for t, color in reported.goals),
        *(physical(Action.EXCLUSION, color, t, number) for t, color in reported.exclusions),
    ]
    end_evidence = None if reported.sees_end else PERIOD_BOUNDARY_INFERRED
    anchors = [
        anchor(reported.start_sec, PERIOD_START, number),
        anchor(reported.end_sec, PERIOD_END, number, evidence=end_evidence),
    ]
    for start_sec, end_sec in reported.stoppages:
        is_doubtful = end_sec - start_sec < SUSPECT_SEC
        anchors.append(anchor(start_sec, STOPPAGE_START, number, StoppageReason.GOAL))
        anchors.append(anchor(end_sec, STOPPAGE_END, number, needs_review=is_doubtful))
    short = []
    if reported.last_whistle_sec is not None:
        evidence = f"{GOAL_STOPPAGE_END_INFERRED}: cut off."
        short = [
            anchor(reported.last_whistle_sec, STOPPAGE_START, number, StoppageReason.GOAL),
            anchor(reported.end_sec - 0.5, STOPPAGE_END, number, evidence=evidence),
        ]
    return PhysicalTimeline(
        events=sorted(events, key=lambda event: event.video_time_sec),
        anchors=sorted(anchors, key=lambda item: item.video_time_sec),
        short_stoppages=short,
    )


def _align(number: int, reported: Reported) -> AlignedMatch:
    rows = [(number, *row) for row in reported.rows]
    return align_protocol(
        protocol_of(rows),
        _timeline(number, reported),
        _periods(number, reported),
        NOMINAL_SEC,
        PROFILE,
    )


@pytest.mark.parametrize(
    ("number", "reported"),
    [pytest.param(2, SECOND, id="period 2"), pytest.param(4, FOURTH, id="period 4")],
)
def test_every_goal_of_the_real_match_takes_its_time_in_the_video(
    number: int, reported: Reported
) -> None:
    match = _align(number, reported)

    goals = [row for row in match.rows if row.row.action_code == GOAL_CODE]
    placements = ["outside" if time_sec is None else "matched" for time_sec in reported.truth]
    assert tuple(row.video_time_sec for row in goals) == reported.truth
    assert [row.placement.value for row in goals] == placements
    assert match.dropped_false_goals == reported.false_goals
    starts = {a.video_time_sec for a in match.anchors if a.type == STOPPAGE_START}
    removed = {start_sec for start_sec, _ in reported.stoppages} - starts
    assert removed == set(reported.false_stoppages)


def test_the_goals_of_penalties_are_marked() -> None:
    fourth = _align(4, FOURTH)

    throws = [(row.row.clock, row.row.action_code) for row in fourth.rows if row.is_penalty_throw]

    assert throws == [("7:14", "Г"), ("2:15", "НР")]


def test_a_goal_that_was_reported_40_seconds_late_takes_no_row() -> None:
    # The same period as the model wrote it: 1:12.5 as 112.5, and the restart outside the clip.
    late = {459.3: 499.3}
    goals = tuple((late.get(t, t), color) for t, color in SECOND.goals)
    stoppages = tuple(
        (500.8, 515.8) if start == 460.8 else (start, end) for start, end in SECOND.stoppages
    )
    misreported = Reported(
        duration_sec=SECOND.duration_sec,
        start_sec=SECOND.start_sec,
        end_sec=SECOND.end_sec,
        rows=SECOND.rows,
        goals=goals,
        stoppages=stoppages,
        truth=(),
        exclusions=SECOND.exclusions,
        last_whistle_sec=SECOND.last_whistle_sec,
        sees_end=False,
    )

    match = _align(2, misreported)

    goals_of_blue = [
        (row.video_time_sec, row.placement.value)
        for row in match.rows
        if row.row.action_code == GOAL_CODE and row.cap_color == "blue"
    ]
    # Two goals within 38 s cannot be 44 s of clean time apart, so the first one is estimated.
    assert goals_of_blue[1:] == [(537.55, "matched"), (647.8, "matched")]
    assert goals_of_blue[0][1] == "interpolated"
