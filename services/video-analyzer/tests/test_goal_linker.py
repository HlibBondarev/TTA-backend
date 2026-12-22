"""Deterministic isLeadToGoal goal linker (#178)."""

from __future__ import annotations

import pytest

from tests.support import make_context
from video_analyzer.pass1.goal_linker import (
    GoalLinkOutcome,
    GoalLinkResult,
    GoalLinkRules,
    active_time_between,
    link_goals,
)
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import (
    DISCIPLINARY_CAUSE,
    LIVE_PLAY_CAUSE,
    DefaultProfile,
    WaterPoloProfile,
)

STOP = TimeAnchorType.STOPPAGE_START
RESUME = TimeAnchorType.STOPPAGE_END
RULES = GoalLinkRules.for_profile(WaterPoloProfile())
_DEFINITIONS = {d.event_definition_id: d for d in make_context().event_catalog}

LIVE_PLAY_POSITIVE = (wp.ASSIST, wp.KEY_PASS, wp.STEAL)
LIVE_PLAY_NEGATIVE = (
    wp.PLAYER_BEATEN,
    wp.TURNOVER,
    wp.BAD_PASS,
    wp.BALL_UNDER,
    wp.GOALKEEPER_ERROR,
)
DISCIPLINARY_POSITIVE = (wp.EXCLUSION_EARNED, wp.PENALTY_EARNED)
DISCIPLINARY_NEGATIVE = (
    wp.EXCLUSION,
    wp.PENALTY_COMMITTED,
    wp.RED_CARD,
)


def _event(
    definition_id: EventDefinitionId,
    time_sec: float,
    period: int = 1,
    acting_team: str = "tracked",
) -> Pass1EventCandidate:
    return Pass1EventCandidate(
        video_time_sec=time_sec,
        definition=_DEFINITIONS[definition_id],
        period_number=period,
        actor_bbox_normalized=None,
        pool_zone_hint=None,
        cap_color_hint=None,
        confidence=0.9,
        acting_team=acting_team,  # type: ignore[arg-type]
    )


def _stoppage(start: float, end: float, period: int = 1) -> list[Pass1AnchorCandidate]:
    return [
        Pass1AnchorCandidate(
            video_time_sec=time_sec,
            period_number=period,
            type=anchor_type,
            confidence=0.9,
            verified=True,
        )
        for time_sec, anchor_type in ((start, STOP), (end, RESUME))
    ]


def _link(
    events: list[Pass1EventCandidate], anchors: list[Pass1AnchorCandidate] | None = None
) -> GoalLinkResult:
    return link_goals(events, anchors or [], RULES)


def _linked_pairs(events: list[Pass1EventCandidate], result: GoalLinkResult) -> list[tuple]:
    return [
        (events[d.cause_index].video_time_sec, events[d.goal_index].video_time_sec)
        for d in result.links
        if d.cause_index is not None
    ]


# ----------------------------------------------------------------------------- cause classes


@pytest.mark.parametrize("cause_id", LIVE_PLAY_POSITIVE)
def test_live_play_positive_cause_links_to_a_scored_goal(cause_id: EventDefinitionId) -> None:
    events = [_event(cause_id, 100.0), _event(wp.GOAL, 105.0)]

    result = _link(events)

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].cause_class == LIVE_PLAY_CAUSE
    assert result.links[0].active_sec == pytest.approx(5.0)


@pytest.mark.parametrize("cause_id", LIVE_PLAY_NEGATIVE)
def test_live_play_negative_cause_links_to_a_conceded_goal(cause_id: EventDefinitionId) -> None:
    events = [_event(cause_id, 100.0), _event(wp.GOAL_CONCEDED, 104.0)]

    assert _link(events).cause_indices() == frozenset({0})


@pytest.mark.parametrize(
    ("cause_id", "goal_id"),
    [(cause, wp.GOAL) for cause in DISCIPLINARY_POSITIVE]
    + [(cause, wp.GOAL_CONCEDED) for cause in DISCIPLINARY_NEGATIVE],
)
def test_disciplinary_cause_links_within_25_seconds(
    cause_id: EventDefinitionId, goal_id: EventDefinitionId
) -> None:
    events = [_event(cause_id, 100.0), _event(goal_id, 120.0)]

    result = _link(events)

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].cause_class == DISCIPLINARY_CAUSE


def test_red_card_links_in_active_time_across_a_stoppage() -> None:
    events = [_event(wp.RED_CARD, 100.0), _event(wp.GOAL_CONCEDED, 185.0)]
    anchors = _stoppage(105.0, 165.0)

    result = _link(events, anchors)

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].cause_class == DISCIPLINARY_CAUSE
    assert result.links[0].active_sec == pytest.approx(25.0)


def test_non_cause_definitions_are_never_linked() -> None:
    events = [_event(wp.SHOT_ON_GOAL, 100.0), _event(wp.GOAL, 101.0)]

    result = _link(events)

    assert result.links == []
    assert result.decisions[0].outcome == GoalLinkOutcome.NO_CANDIDATE


# ----------------------------------------------------------------------------- boundaries


@pytest.mark.parametrize(
    ("cause_id", "goal_id", "window_sec"),
    [
        (wp.STEAL, wp.GOAL, 12.0),
        (wp.EXCLUSION, wp.GOAL_CONCEDED, 25.0),
        (wp.RED_CARD, wp.GOAL_CONCEDED, 25.0),
    ],
)
def test_window_boundary_is_inclusive(
    cause_id: EventDefinitionId, goal_id: EventDefinitionId, window_sec: float
) -> None:
    events = [_event(cause_id, 1000.0), _event(goal_id, 1000.0 + window_sec)]

    assert _link(events).cause_indices() == frozenset({0})


@pytest.mark.parametrize(
    ("cause_id", "goal_id", "window_sec"),
    [
        (wp.STEAL, wp.GOAL, 12.0),
        (wp.EXCLUSION, wp.GOAL_CONCEDED, 25.0),
        (wp.RED_CARD, wp.GOAL_CONCEDED, 25.0),
    ],
)
def test_cause_just_outside_its_window_is_not_linked(
    cause_id: EventDefinitionId, goal_id: EventDefinitionId, window_sec: float
) -> None:
    events = [_event(cause_id, 1000.0), _event(goal_id, 1000.0 + window_sec + 0.5)]

    result = _link(events)

    assert result.links == []
    assert result.decisions[0].outcome == GoalLinkOutcome.OUTSIDE_WINDOW


def test_out_of_window_nearest_cause_stops_the_search() -> None:
    # The nearest candidate is too old, so the older Exclusion Earned is never considered.
    events = [
        _event(wp.EXCLUSION_EARNED, 95.0),
        _event(wp.STEAL, 100.0),
        _event(wp.GOAL, 115.0),
    ]

    result = _link(events)

    assert result.links == []
    assert result.decisions[0].cause_index == 1


# ----------------------------------------------------------------------------- stoppages


def test_stoppage_inside_the_live_play_window_blocks_the_link() -> None:
    events = [_event(wp.STEAL, 100.0), _event(wp.GOAL, 106.0)]

    result = _link(events, _stoppage(101.0, 103.0))

    assert result.links == []
    assert result.decisions[0].outcome == GoalLinkOutcome.STOPPAGE_INTERVENED


def test_exclusion_timeout_goal_links_in_active_time() -> None:
    # 6v5 pattern: exclusion, a 60 s timeout, then the goal 20 s of active play later.
    events = [_event(wp.EXCLUSION_EARNED, 100.0), _event(wp.GOAL, 180.0)]

    result = _link(events, _stoppage(110.0, 170.0))

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].active_sec == pytest.approx(20.0)


@pytest.mark.parametrize(
    ("cause_id", "goal_id"),
    [(wp.EXCLUSION_EARNED, wp.GOAL), (wp.EXCLUSION, wp.GOAL_CONCEDED)],
)
def test_timeout_event_never_takes_the_link_from_the_exclusion(
    cause_id: EventDefinitionId, goal_id: EventDefinitionId
) -> None:
    events = [_event(cause_id, 100.0), _event(wp.TIMEOUT, 110.0), _event(goal_id, 180.0)]

    result = _link(events, _stoppage(110.0, 170.0))

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].cause_class == DISCIPLINARY_CAUSE


def test_timeout_event_alone_never_causes_a_goal() -> None:
    result = _link([_event(wp.TIMEOUT, 100.0), _event(wp.GOAL, 105.0)])

    assert result.links == []
    assert result.decisions[0].outcome == GoalLinkOutcome.NO_CANDIDATE


def test_goals_own_stoppage_half_a_second_before_it_does_not_block_the_link() -> None:
    # Ground truth: Player Beaten 1989.0, StoppageStart 1989.0, conceded goal 1989.5.
    events = [_event(wp.PLAYER_BEATEN, 1989.0), _event(wp.GOAL_CONCEDED, 1989.5)]

    result = _link(events, _stoppage(1989.0, 2004.0))

    assert result.cause_indices() == frozenset({0})
    assert result.links[0].active_sec == pytest.approx(0.5)


def test_stoppage_starting_more_than_one_second_before_the_goal_blocks_live_play() -> None:
    events = [_event(wp.PLAYER_BEATEN, 1987.0), _event(wp.GOAL_CONCEDED, 1989.5)]

    result = _link(events, _stoppage(1988.0, 2004.0))

    assert result.decisions[0].outcome == GoalLinkOutcome.STOPPAGE_INTERVENED


def test_stoppage_starting_exactly_one_second_before_the_goal_blocks_live_play() -> None:
    events = [_event(wp.STEAL, 100.0), _event(wp.GOAL, 106.0)]

    result = _link(events, _stoppage(105.0, 120.0))

    assert result.decisions[0].outcome == GoalLinkOutcome.STOPPAGE_INTERVENED


def test_stoppage_starting_less_than_one_second_before_the_goal_is_its_own() -> None:
    events = [_event(wp.STEAL, 100.0), _event(wp.GOAL, 106.0)]

    result = _link(events, _stoppage(105.5, 120.0))

    assert result.cause_indices() == frozenset({0})


def test_sub_millisecond_lead_below_one_second_stays_the_goals_own_stoppage() -> None:
    # 106.0 - 105.0004 = 0.9996 s: less than one second, so the stoppage is the goal's own.
    events = [_event(wp.STEAL, 100.0), _event(wp.GOAL, 106.0)]

    result = _link(events, _stoppage(105.0004, 120.0))

    assert result.cause_indices() == frozenset({0})


def test_float_noise_at_the_one_second_boundary_still_counts_the_stoppage() -> None:
    # 10.1 - 9.1 evaluates to 0.9999999999999996 but is exactly one second.
    events = [_event(wp.STEAL, 5.0), _event(wp.GOAL, 10.1)]

    result = _link(events, _stoppage(9.1, 20.0))

    assert result.decisions[0].outcome == GoalLinkOutcome.STOPPAGE_INTERVENED


def test_sub_millisecond_excess_over_the_window_is_not_linked() -> None:
    events = [_event(wp.STEAL, 1000.0), _event(wp.GOAL, 1012.0004)]

    result = _link(events)

    assert result.decisions[0].outcome == GoalLinkOutcome.OUTSIDE_WINDOW


def test_stoppages_of_other_periods_are_ignored() -> None:
    events = [_event(wp.STEAL, 100.0, period=2), _event(wp.GOAL, 106.0, period=2)]

    assert _link(events, _stoppage(101.0, 103.0, period=1)).cause_indices() == frozenset({0})


def test_active_time_between_subtracts_overlapping_stoppages_once() -> None:
    intervals = [(10.0, 20.0), (15.0, 25.0), (40.0, 60.0)]

    assert active_time_between(intervals, 0.0, 50.0) == pytest.approx(25.0)
    assert active_time_between(intervals, 30.0, 30.0) == pytest.approx(0.0)


# ----------------------------------------------------------------------------- search bounds


def test_earlier_goal_bounds_the_search() -> None:
    events = [
        _event(wp.STEAL, 100.0),
        _event(wp.GOAL_CONCEDED, 103.0),
        _event(wp.GOAL, 106.0),
    ]

    result = _link(events)

    assert result.links == []
    scored = next(d for d in result.decisions if d.goal_index == 2)
    assert scored.outcome == GoalLinkOutcome.NO_CANDIDATE


def test_cause_in_another_period_is_never_linked() -> None:
    events = [_event(wp.STEAL, 100.0, period=1), _event(wp.GOAL, 105.0, period=2)]

    assert _link(events).links == []


def test_polarity_mismatch_is_not_linked() -> None:
    events = [_event(wp.PLAYER_BEATEN, 100.0), _event(wp.GOAL, 102.0)]

    result = _link(events)

    assert result.links == []
    assert result.decisions[0].outcome == GoalLinkOutcome.NO_CANDIDATE


def test_polarity_mismatch_is_skipped_for_the_nearest_eligible_cause() -> None:
    events = [
        _event(wp.STEAL, 100.0),
        _event(wp.PLAYER_BEATEN, 103.0),
        _event(wp.GOAL, 105.0),
    ]

    assert _link(events).cause_indices() == frozenset({0})


def test_one_link_per_goal_picks_the_nearest_cause() -> None:
    events = [
        _event(wp.STEAL, 100.0),
        _event(wp.KEY_PASS, 102.0),
        _event(wp.ASSIST, 104.0),
        _event(wp.GOAL, 106.0),
    ]

    result = _link(events)

    assert result.cause_indices() == frozenset({2})
    assert len(result.links) == 1


def test_opponent_events_and_simultaneous_events_are_not_causes() -> None:
    events = [
        _event(wp.STEAL, 100.0, acting_team="opponent"),
        _event(wp.ASSIST, 105.0),
        _event(wp.GOAL, 105.0),
    ]

    assert _link(events).links == []


def test_goals_are_never_flagged_and_inputs_are_unsorted() -> None:
    events = [
        _event(wp.GOAL, 106.0),
        _event(wp.GOAL_CONCEDED, 200.0),
        _event(wp.STEAL, 100.0),
        _event(wp.BAD_PASS, 195.0),
    ]

    result = _link(events)

    assert _linked_pairs(events, result) == [(100.0, 106.0), (195.0, 200.0)]
    assert result.cause_indices().isdisjoint({0, 1})
    assert [d.goal_index for d in result.decisions] == [0, 1]


def test_neutral_profile_links_nothing() -> None:
    events = [_event(wp.STEAL, 100.0), _event(wp.GOAL, 105.0)]

    result = link_goals(events, [], GoalLinkRules.for_profile(DefaultProfile()))

    assert result.decisions == []


def test_profile_tables_cover_the_issue_definitions() -> None:
    windows = WaterPoloProfile().lead_to_goal_windows

    assert set(windows) == {
        *LIVE_PLAY_POSITIVE,
        *LIVE_PLAY_NEGATIVE,
        *DISCIPLINARY_POSITIVE,
        *DISCIPLINARY_NEGATIVE,
    }
    assert wp.TIMEOUT not in windows
    assert WaterPoloProfile().goal_event_ids == {wp.GOAL, wp.GOAL_CONCEDED}
    assert windows.keys().isdisjoint(WaterPoloProfile().goal_event_ids)
