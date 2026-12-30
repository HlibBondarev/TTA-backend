"""``SHOT_DIRECTION_INCONSISTENT`` (#207): a shot's last sustained flight away from its goal."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass2.refined_matching import (
    TIME_SOURCE_BALL_RELEASE,
    TIME_SOURCE_PASS1,
    BoxSample,
    TimeRefinement,
)
from video_analyzer.pass2.shot_direction import (
    SIDE_LEFT,
    SIDE_RIGHT,
    ShotDirectionStatus,
    candidate_shot_direction,
    check_shot_direction,
    flight_legs,
    target_goal_side,
)
from video_analyzer.sport.profile import (
    DEFAULT_PASS2_GUARDRAIL_SPEC,
    Pass2Window,
    WaterPoloProfile,
)

PROFILE = WaterPoloProfile()
SPEC = DEFAULT_PASS2_GUARDRAIL_SPEC
FRAME_W, FRAME_H = 300, 400
DIAGONAL = 500.0
STEP_SEC = 0.25
BALL_SIZE = 10.0
BALL_Y = 200.0
PASS1_TIME = 10.0
RELEASE_TIME = 8.0
FAST_STEP_PX = 50.0
"""0.25 s per step: 50 px / 500 px / 0.25 s = 0.4 diagonals per second."""
SLOW_STEP_PX = 10.0
"""0.08 diagonals per second: below the flight speed."""
WINDOW = Pass2Window(4.0, 1.5)


def _ball(time_sec: float, x: float) -> BoxSample:
    return BoxSample(
        round(time_sec / STEP_SEC), time_sec, (x, BALL_Y, x + BALL_SIZE, BALL_Y + 10), 0.9
    )


def _vertical_ball(index: int) -> BoxSample:
    """A ball moving 10 px left and 37 px down per 0.25 s sample from 8.5 s."""
    x, y = 200.0 - 10.0 * index, 100.0 + 37.0 * index
    return BoxSample(34 + index, 8.5 + index * STEP_SEC, (x, y, x + BALL_SIZE, y + BALL_SIZE), 0.9)


def _path(start: float, x0: float, steps: list[float]) -> list[BoxSample]:
    """Ball samples every 0.25 s from ``start``, moving by ``steps`` pixels per sample."""
    samples = [_ball(start, x0)]
    for index, step in enumerate(steps, 1):
        samples.append(_ball(start + index * STEP_SEC, samples[-1].bbox[0] + step))
    return samples


def _anchor(source: str = TIME_SOURCE_BALL_RELEASE) -> TimeRefinement:
    release = RELEASE_TIME if source == TIME_SOURCE_BALL_RELEASE else PASS1_TIME
    return TimeRefinement(PASS1_TIME, release, source, WINDOW)


def _check(balls: list[BoxSample], target: str | None = SIDE_RIGHT, anchor=None):
    return check_shot_direction(balls, anchor or _anchor(), target, DIAGONAL, SPEC)


# ------------------------------------------------------------------ flights


def test_flight_legs_need_two_fast_segments_in_one_direction() -> None:
    single = _path(8.0, 100.0, [FAST_STEP_PX])

    assert flight_legs(single, DIAGONAL, SPEC) == []


def test_flight_legs_measure_the_horizontal_speed_of_a_sustained_flight() -> None:
    legs = flight_legs(_path(8.0, 100.0, [-FAST_STEP_PX] * 3), DIAGONAL, SPEC)

    assert len(legs) == 1
    assert legs[0].segments == 3
    assert legs[0].start_sec == pytest.approx(8.0)
    assert legs[0].end_sec == pytest.approx(8.75)
    assert legs[0].x_speed == pytest.approx(-0.4)


def test_flight_legs_split_on_a_direction_change() -> None:
    balls = _path(8.0, 100.0, [FAST_STEP_PX, FAST_STEP_PX, -FAST_STEP_PX, -FAST_STEP_PX])

    legs = flight_legs(balls, DIAGONAL, SPEC)

    assert [leg.x_speed > 0 for leg in legs] == [True, False]
    assert legs[1].start_sec == pytest.approx(8.5)


def test_flight_legs_split_on_a_slow_segment() -> None:
    balls = _path(8.0, 100.0, [FAST_STEP_PX, SLOW_STEP_PX, FAST_STEP_PX])

    assert flight_legs(balls, DIAGONAL, SPEC) == []


def test_flight_legs_do_not_link_across_a_sampling_gap() -> None:
    first = _path(8.0, 100.0, [FAST_STEP_PX])
    # 1.25 s later: longer than the 0.75 s a ball sample may be linked across.
    second = _path(9.5, first[-1].bbox[0] + 5 * FAST_STEP_PX, [FAST_STEP_PX])

    assert flight_legs(first + second, DIAGONAL, SPEC) == []


def test_flight_legs_keep_the_best_ball_of_a_frame() -> None:
    balls = _path(8.0, 100.0, [FAST_STEP_PX, FAST_STEP_PX])
    decoy = BoxSample(balls[1].frame_index, balls[1].video_time_sec, (0, 0, 10, 10), 0.1)

    legs = flight_legs([*balls, decoy], DIAGONAL, SPEC)

    assert len(legs) == 1
    assert legs[0].segments == 2


# ------------------------------------------------------------------ decision


def test_flight_away_from_the_target_goal_is_inconsistent() -> None:
    check = _check(_path(8.5, 200.0, [-FAST_STEP_PX] * 3))

    assert check.status == ShotDirectionStatus.EVALUATED
    assert check.inconsistent
    assert check.away_speed == pytest.approx(0.4)


def test_flight_towards_the_target_goal_is_consistent() -> None:
    check = _check(_path(8.5, 100.0, [FAST_STEP_PX] * 3))

    assert check.status == ShotDirectionStatus.EVALUATED
    assert not check.inconsistent
    assert check.away_speed == pytest.approx(-0.4)


def test_left_target_goal_mirrors_the_direction() -> None:
    check = _check(_path(8.5, 100.0, [FAST_STEP_PX] * 3), target=SIDE_LEFT)

    assert check.inconsistent


def test_slow_drift_away_from_the_goal_is_not_inconsistent() -> None:
    # 3 segments of 0.30 diag/s, but mostly vertical: the horizontal speed stays at 0.08.
    balls = [_vertical_ball(index) for index in range(4)]

    check = _check(balls)

    assert check.status == ShotDirectionStatus.EVALUATED
    assert not check.inconsistent


def test_the_last_flight_before_the_pass1_time_decides() -> None:
    # Build-up pass towards the goal, then the event's own flight away from it (event 012).
    build_up = _path(8.0, 100.0, [FAST_STEP_PX, FAST_STEP_PX])
    away = _path(9.0, 200.0, [-FAST_STEP_PX] * 3)

    check = _check(build_up + away)

    assert check.leg is not None
    assert check.leg.start_sec == pytest.approx(9.0)
    assert check.inconsistent


def test_a_flight_starting_after_the_pass1_time_is_ignored() -> None:
    shot = _path(8.5, 100.0, [FAST_STEP_PX, FAST_STEP_PX])
    rebound = _path(10.25, 250.0, [-FAST_STEP_PX] * 3)

    check = _check(shot + rebound)

    assert check.leg is not None
    assert check.leg.start_sec == pytest.approx(8.5)
    assert not check.inconsistent


def test_a_flight_before_the_release_is_ignored() -> None:
    check = _check(_path(6.0, 200.0, [-FAST_STEP_PX] * 3))

    assert check.status == ShotDirectionStatus.NO_FLIGHT
    assert not check.inconsistent


def test_without_a_release_the_shot_is_not_judged() -> None:
    check = _check(_path(8.5, 200.0, [-FAST_STEP_PX] * 3), anchor=_anchor(TIME_SOURCE_PASS1))

    assert check.status == ShotDirectionStatus.NO_RELEASE
    assert not check.inconsistent


def test_without_a_target_side_the_shot_is_not_judged() -> None:
    check = _check(_path(8.5, 200.0, [-FAST_STEP_PX] * 3), target=None)

    assert check.status == ShotDirectionStatus.NO_TARGET_SIDE
    assert not check.inconsistent


def test_without_any_ball_the_shot_is_not_judged() -> None:
    check = _check([])

    assert check.status == ShotDirectionStatus.NO_FLIGHT
    assert check.to_debug_dict()["flight"] is None


def test_debug_dict_records_the_decision() -> None:
    payload = _check(_path(8.5, 200.0, [-FAST_STEP_PX] * 3)).to_debug_dict()

    assert payload["status"] == "EVALUATED"
    assert payload["targetSide"] == SIDE_RIGHT
    assert payload["awaySpeed"] == pytest.approx(0.4)
    assert payload["flight"]["segments"] == 3
    assert payload["inconsistent"] is True


# ------------------------------------------------------------------ target goal


@pytest.mark.parametrize(
    ("name", "is_positive", "defended", "expected"),
    [
        ("Shot on Goal", True, SIDE_LEFT, SIDE_RIGHT),
        ("Missed Shot", False, SIDE_RIGHT, SIDE_LEFT),
        ("Goal", True, SIDE_LEFT, SIDE_RIGHT),
        ("Save", True, SIDE_LEFT, SIDE_LEFT),
        ("Shot on Goal", True, None, None),
        ("Steal", True, SIDE_LEFT, None),
    ],
)
def test_target_goal_side_follows_the_rule_and_the_orientation(
    name: str, is_positive: bool, defended: str | None, expected: str | None
) -> None:
    candidate = make_candidate(make_context(), name, is_positive)
    candidate.orientation_defended_side = defended

    assert target_goal_side(candidate, PROFILE) == expected


def test_candidate_check_skips_events_that_are_not_shots() -> None:
    candidate = make_candidate(make_context(), "Steal")
    candidate.orientation_defended_side = SIDE_LEFT

    balls = _path(8.5, 200.0, [-FAST_STEP_PX] * 3)
    assert (
        candidate_shot_direction(candidate, PROFILE, balls, _anchor(), (FRAME_W, FRAME_H)) is None
    )


def test_candidate_check_never_judges_a_save_although_it_is_a_shot() -> None:
    save = replace(make_candidate(make_context(), "Save"), orientation_defended_side="left")
    away = _path(8.5, 200.0, [-FAST_STEP_PX, -FAST_STEP_PX, -FAST_STEP_PX])

    assert save.definition.is_shot is True
    assert candidate_shot_direction(save, PROFILE, away, _anchor(), (FRAME_W, FRAME_H)) is None


def test_candidate_check_flags_a_shot_flying_away_from_the_attacked_goal() -> None:
    candidate = make_candidate(make_context(), "Shot on Goal", time_sec=PASS1_TIME)
    candidate.orientation_defended_side = SIDE_LEFT
    balls = _path(8.5, 200.0, [-FAST_STEP_PX] * 3)

    check = candidate_shot_direction(candidate, PROFILE, balls, _anchor(), (FRAME_W, FRAME_H))

    assert check is not None
    assert check.target_side == SIDE_RIGHT
    assert check.inconsistent


def test_a_stricter_away_speed_keeps_the_flight_consistent() -> None:
    strict = replace(SPEC, shot_away_min_speed=0.5)
    balls = _path(8.5, 200.0, [-FAST_STEP_PX] * 3)

    check = check_shot_direction(balls, _anchor(), SIDE_RIGHT, DIAGONAL, strict)

    assert check.status == ShotDirectionStatus.EVALUATED
    assert not check.inconsistent
