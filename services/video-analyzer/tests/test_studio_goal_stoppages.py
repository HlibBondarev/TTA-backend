"""Goal stoppages without a reported restart, and whistles at the end of a period (#285)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from tests.studio_analysis_support import (
    NOMINAL_SEC,
    PERIOD_END,
    PERIOD_START,
    STOPPAGE_END,
    STOPPAGE_START,
    FakeVision,
    anchor,
    heard,
    match_periods,
    physical,
    protocol_of,
    seen,
    studio_context,
)
from tests.test_studio_draft_assembly import assemble, only
from tests.test_studio_pass1_dual import watch
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.chunk_time import restore_minute_offsets
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1ChunkResult, Pass1RawAnchor
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.aligned_match import (
    AlignedMatch,
    drop_dead_time_events,
    match_without_protocol,
)
from video_analyzer.studio.dual_vision import PhysicalChunkResult
from video_analyzer.studio.goal_stoppages import (
    GOAL_STOPPAGE_END_INFERRED,
    GoalStoppageRecovery,
    SeenPlay,
)
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import PhysicalAction as Action
from video_analyzer.studio.physical_actions import build_action_catalog
from video_analyzer.studio.physical_timeline import merge_answers
from video_analyzer.studio.protocol_aligner import align_protocol

PROFILE = studio_context().profile
GOAL = StoppageReason.GOAL
START_SEC = 100.0


def _recover(
    stoppages: Sequence[Pass1AnchorCandidate] = (),
    reason: StoppageReason | None = GOAL,
    **play: Any,
) -> tuple[list[tuple[float, str]], list[str]]:
    """Recover a stoppage at 100 s that has no end."""
    values: dict[str, Any] = {"goals_sec": [], "live_sec": [], "end_sec": 600.0}
    unpaired = anchor(START_SEC, STOPPAGE_START, reason=reason)
    found, warnings = GoalStoppageRecovery(PROFILE).recover(
        stoppages, [unpaired], SeenPlay(**(values | play))
    )
    return [(item.video_time_sec, item.type.value) for item in found], warnings


def _pair(start_sec: float, end_sec: float) -> list[Pass1AnchorCandidate]:
    return [anchor(start_sec, STOPPAGE_START, reason=GOAL), anchor(end_sec, STOPPAGE_END)]


# --------------------------------------------------------------------- the estimated end


@pytest.mark.parametrize(
    ("play", "end_sec"),
    [
        pytest.param({}, 115.0, id="usual length"),
        pytest.param({"live_sec": [113.0, 140.0]}, 112.5, id="play goes on"),
        pytest.param({"live_sec": [110.0]}, 109.5, id="play goes on soon"),
        pytest.param({"live_sec": [107.5]}, 107.0, id="the shortest stoppage"),
        pytest.param({"live_sec": [101.4]}, 115.0, id="an action at the whistle"),
        pytest.param({"goals_sec": [104.0]}, 115.0, id="a late report of the goal itself"),
        pytest.param({"goals_sec": [110.0]}, 115.0, id="a very late report of the goal itself"),
        pytest.param({"end_sec": 110.0}, 109.5, id="end of the period"),
        pytest.param({"stoppages": _pair(109.0, 130.0)}, 108.5, id="next stoppage"),
    ],
)
def test_a_goal_stoppage_ends_before_play_goes_on(play: dict[str, Any], end_sec: float) -> None:
    found, warnings = _recover(**play)

    assert found[:2] == [(START_SEC, "StoppageStart"), (end_sec, "StoppageEnd")]
    assert [kind for _, kind in found] == ["StoppageStart", "StoppageEnd"] * (len(found) // 2)
    assert [warning.split(":")[0] for warning in warnings] == [GOAL_STOPPAGE_END_INFERRED]


@pytest.mark.parametrize(("goal_sec", "is_kept"), [(99.0, True), (101.0, True), (94.0, False)])
def test_a_whistle_without_a_reason_belongs_to_the_goal_before_it(
    goal_sec: float, is_kept: bool
) -> None:
    found, _ = _recover(reason=None, goals_sec=[goal_sec])

    assert bool(found) == is_kept


@pytest.mark.parametrize(
    "values",
    [
        pytest.param({"reason": StoppageReason.TIMEOUT}, id="not a goal"),
        pytest.param({"stoppages": _pair(103.0, 130.0)}, id="no room before the next stoppage"),
        pytest.param({"stoppages": _pair(90.0, 130.0)}, id="play stands still already"),
        pytest.param({"live_sec": [101.5]}, id="play never stopped"),
        pytest.param({"live_sec": [107.4]}, id="play goes on too soon for a stoppage"),
    ],
)
def test_other_unpaired_whistles_stay_dropped(values: dict[str, Any]) -> None:
    found, warnings = _recover(**values)

    assert START_SEC not in [time_sec for time_sec, _ in found]
    assert warnings == []


# --------------------------------------------------------------------- the merged timeline


def _stoppages(timeline: PhysicalTimeline) -> list[tuple[float, str]]:
    return [
        (item.video_time_sec, item.type.value)
        for item in timeline.anchors
        if item.type in (STOPPAGE_START, STOPPAGE_END)
    ]


def test_an_unpaired_goal_whistle_before_a_complete_stoppage_is_recovered(tmp_path: Path) -> None:
    # The first period only makes sure that the warnings name the second one.
    vision = FakeVision(
        [seen(498.0, "GOAL"), seen(700.0, "GOAL", "blue")],
        [
            heard(499.5, STOPPAGE_START, GOAL),
            heard(560.0, STOPPAGE_START, StoppageReason.TIMEOUT),
            heard(701.0, STOPPAGE_START, GOAL),
            heard(725.0, STOPPAGE_END),
        ],
    )

    timeline = watch(vision, match_periods((1, 300.0), (2, 600.0)), tmp_path)

    assert _stoppages(timeline) == [
        (499.5, "StoppageStart"),
        (514.5, "StoppageEnd"),
        (701.0, "StoppageStart"),
        (725.0, "StoppageEnd"),
    ]
    inferred = next(item for item in timeline.anchors if item.video_time_sec == 514.5)
    assert inferred.needs_review
    assert (inferred.evidence or "").startswith(GOAL_STOPPAGE_END_INFERRED)
    assert "Period 2: dropped unpaired StoppageStart at 560.0s." in timeline.warnings
    assert not any(warning.startswith("Period 1:") for warning in timeline.warnings)


@pytest.mark.parametrize("has_protocol", [True, False])
def test_an_action_soon_after_an_unpaired_goal_whistle_stays_in_the_draft(
    tmp_path: Path, has_protocol: bool
) -> None:
    vision = FakeVision(
        [seen(98.0, "GOAL"), seen(110.0, "STEAL", "blue")], [heard(100.0, STOPPAGE_START, GOAL)]
    )
    periods = match_periods((1, 576.0))
    timeline = watch(vision, periods, tmp_path)
    protocol = protocol_of([(1, "6:38", "white", 2, "Г")])

    match = (
        align_protocol(protocol, timeline, periods, NOMINAL_SEC, PROFILE)
        if has_protocol
        else match_without_protocol(timeline, PROFILE)
    )
    drop_dead_time_events(match)
    entries = assemble(match, periods)

    assert _stoppages(timeline) == [(100.0, "StoppageStart"), (109.5, "StoppageEnd")]
    assert only(entries, wp.STEAL).event.video_time_sec == 110.0
    assert only(entries, wp.GOAL).event.video_time_sec == 98.0


@pytest.mark.parametrize("action", ["GOAL", "ASSIST"])
def test_a_late_report_about_the_goal_does_not_end_its_stoppage(
    tmp_path: Path, action: str
) -> None:
    vision = FakeVision(
        [seen(98.0, "GOAL"), seen(104.0, action)], [heard(100.0, STOPPAGE_START, GOAL)]
    )

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    assert _stoppages(timeline) == [(100.0, "StoppageStart"), (115.0, "StoppageEnd")]


def test_the_last_goal_of_a_period_leaves_no_open_stoppage(tmp_path: Path) -> None:
    vision = FakeVision(
        [seen(594.0, "GOAL")], [heard(594.5, STOPPAGE_START, GOAL), heard(599.0, PERIOD_END)]
    )

    timeline = watch(vision, match_periods((1, 600.0)), tmp_path)

    assert _stoppages(timeline) == []
    # The aligner still learns that play stopped.
    assert [item.video_time_sec for item in timeline.short_stoppages] == [594.5, 598.5]


# --------------------------------------------------------------------- minutes without a colon


class _VisionWithoutColons(FakeVision):
    """Writes ``1:14`` as ``114``, as the real model once did for a whole chunk."""

    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        answer = super().analyze(chunk, prompt)
        for item in (*answer.physical_events, *answer.time_anchors):
            item.time_sec = item.time_sec // 60 * 100 + item.time_sec % 60
        return answer


def test_a_stoppage_whose_end_seemed_to_lie_behind_the_clip_is_restored(tmp_path: Path) -> None:
    vision = _VisionWithoutColons(
        [seen(19.0, "STEAL"), seen(72.5, "GOAL", "blue")],
        [heard(74.0, STOPPAGE_START, GOAL), heard(99.0, STOPPAGE_END)],
    )

    timeline = watch(vision, match_periods((1, 120.0)), tmp_path)

    assert [event.video_time_sec for event in timeline.events] == [19.0, 72.5]
    assert _stoppages(timeline) == [(74.0, "StoppageStart"), (99.0, "StoppageEnd")]
    assert any("read 3 Pass 1 offset(s) as minutes" in text for text in timeline.warnings)


@pytest.mark.parametrize(
    "offsets",
    [
        pytest.param([19.0, 112.5, 114.0], id="all inside the clip"),
        pytest.param([75.0, 114.0, 139.0], id="counts 75 seconds"),
        pytest.param([114.0, 175.0], id="no such second"),
        pytest.param([114.0, 230.0], id="outside the clip in any case"),
        pytest.param([], id="nothing seen"),
    ],
)
def test_offsets_that_may_be_seconds_stay_as_they_are(offsets: list[float]) -> None:
    anchors = [
        Pass1RawAnchor(time_sec=time_sec, period_number=1, type=STOPPAGE_START, confidence=0.9)
        for time_sec in offsets
    ]
    answer = Pass1ChunkResult(time_anchors=anchors)

    result, warnings = restore_minute_offsets(VideoChunk(12, 1260.0, 1380.0, Path("c.mp4")), answer)

    assert result is answer
    assert warnings == []


# The first three clips of a match with the default options.
CLIPS = [VideoChunk(i, 105.0 * i, 105.0 * i + 120.0, Path("c.mp4")) for i in range(3)]


def _merged_offsets(answers: dict[int, list[float]]) -> tuple[dict[int, list[float]], list[str]]:
    """Merge what some clips reported; return their offsets as they were understood."""
    merged = merge_answers(
        [
            (CLIPS[i], PhysicalChunkResult(physical_events=[seen(t, "STEAL") for t in offsets]))
            for i, offsets in answers.items()
        ],
        build_action_catalog(studio_context().event_catalog),
        match_periods((1, 600.0)),
        0.5,
        PROFILE,
    )
    offsets = {
        chunk.index: [event.time_sec for event in result.period_events]
        for chunk, result in merged.results
    }
    return offsets, merged.warnings


@pytest.mark.parametrize(
    ("answers", "expected", "reading"),
    [
        pytest.param({1: [110.0, 130.0]}, [5.0, 25.0], "global timeline", id="nobody else"),
        pytest.param(
            {0: [110.0], 1: [110.0, 155.0]}, [5.0, 50.0], "global timeline", id="clip before"
        ),
        pytest.param(
            {1: [110.0, 155.0], 2: [10.0]}, [70.0, 115.0], "minutes and seconds", id="clip after"
        ),
        # The other clip has to be understood first.
        pytest.param(
            {1: [110.0, 155.0], 2: [220.0]}, [70.0, 115.0], "minutes and seconds", id="both wrong"
        ),
        pytest.param(
            {1: [110.0, 155.0], 2: [13.0]}, [70.0, 115.0], "minutes and seconds", id="3 s apart"
        ),
        pytest.param(
            {1: [110.0, 155.0], 2: [13.1]}, [5.0, 50.0], "global timeline", id="too far apart"
        ),
        pytest.param(
            {0: [110.0], 1: [110.0, 155.0], 2: [10.0]},
            [5.0, 50.0],
            "global timeline",
            id="contradicting clips",
        ),
        # What lies outside of its own clip proves nothing.
        pytest.param(
            {0: [220.0], 1: [110.0, 155.0]}, [5.0, 50.0], "global timeline", id="nonsense"
        ),
    ],
)
def test_the_clips_around_an_ambiguous_answer_tell_how_to_read_it(
    answers: dict[int, list[float]], expected: list[float], reading: str
) -> None:
    offsets, warnings = _merged_offsets(answers)

    assert offsets[1] == expected
    (warning,) = [text for text in warnings if "ambiguous" in text]
    assert "Chunk 1:" in warning
    assert f"read as {reading}" in warning


def test_unambiguous_minutes_of_a_later_clip_are_still_restored() -> None:
    offsets, warnings = _merged_offsets({1: [19.0, 114.0, 139.0]})

    assert offsets[1] == [19.0, 74.0, 99.0]
    assert any("read 2 Pass 1 offset(s) as minutes" in text for text in warnings)
    assert not any("ambiguous" in text for text in warnings)


def test_minutes_are_never_restored_in_an_answer_that_fits_the_global_timeline() -> None:
    anchors = [
        Pass1RawAnchor(time_sec=time_sec, period_number=1, type=STOPPAGE_START, confidence=0.9)
        for time_sec in (110.0, 130.0)
    ]
    answer = Pass1ChunkResult(time_anchors=anchors)

    result, warnings = restore_minute_offsets(CLIPS[1], answer)

    assert result is answer
    assert warnings == []


# --------------------------------------------------------------------- with the protocol


def _align(
    rows: Sequence[Any], events: Sequence[Any], *anchors: Any, **values: Any
) -> AlignedMatch:
    timeline = PhysicalTimeline(
        events=list(events),
        anchors=[anchor(0.0, PERIOD_START), *anchors, anchor(576.0, PERIOD_END)],
        **values,
    )
    periods = match_periods((1, 576.0))
    return align_protocol(protocol_of(rows), timeline, periods, NOMINAL_SEC, PROFILE)


def test_an_estimated_end_disappears_with_its_false_goal() -> None:
    estimated = anchor(
        315.0, STOPPAGE_END, needs_review=True, evidence=f"{GOAL_STOPPAGE_END_INFERRED}: x"
    )

    match = _align(
        ((1, "7:00", "white", 2, "Г"),),
        [physical(Action.GOAL, "white", 72.0), physical(Action.GOAL, "blue", 299.0)],
        *_pair(72.5, 100.0),
        anchor(300.0, STOPPAGE_START, reason=GOAL),
        estimated,
    )

    assert match.pruned_goal_stoppages == 1
    assert [item.video_time_sec for item in match.anchors] == [0.0, 72.5, 100.0, 576.0]


@pytest.mark.parametrize("goal_sec", [571.0, 573.0, 576.5])
def test_the_end_of_the_period_confirms_a_goal(goal_sec: float) -> None:
    earlier = physical(Action.GOAL, "white", 560.0)
    last = physical(Action.GOAL, "white", goal_sec)

    match = _align(((1, "0:05", "white", 2, "Г"),), [earlier, last])

    assert match.rows[0].event is last
    assert match.dropped_false_goals == 1


def test_a_whistle_that_the_end_of_the_period_cut_off_confirms_a_goal() -> None:
    earlier = physical(Action.GOAL, "white", 550.0)
    last = physical(Action.GOAL, "white", 569.0)
    cut_off = [
        anchor(570.0, STOPPAGE_START, reason=GOAL),
        anchor(575.5, STOPPAGE_END, evidence=f"{GOAL_STOPPAGE_END_INFERRED}: x"),
    ]

    match = _align(((1, "0:15", "white", 2, "Г"),), [earlier, last], short_stoppages=cut_off)

    assert match.rows[0].event is last
