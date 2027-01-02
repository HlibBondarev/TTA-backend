"""Tests of the draft events of both teams, before their players are known (#279)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from uuid import UUID

import pytest

from tests.protocol_support import CLEAN_ROWS, Row, lineup_id, studio_payload
from tests.studio_analysis_support import (
    ACTOR_BOX,
    NOMINAL_SEC,
    OTHER_BOX,
    PERIOD_END,
    PERIOD_START,
    STOPPAGE_END,
    STOPPAGE_START,
    anchor,
    film,
    match_periods,
    periods_of,
    physical,
    protocol_of,
    studio_context,
    studio_project,
    timeline_of,
)
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.profile import StoppageReason
from video_analyzer.studio.aligned_match import (
    AlignedMatch,
    PlacedRow,
    Placement,
    drop_dead_time_events,
    match_without_protocol,
)
from video_analyzer.studio.draft_assembly import DraftAssembler
from video_analyzer.studio.draft_entry import DraftEntry, candidate_of, index_catalog
from video_analyzer.studio.draft_models import StudioCapColors
from video_analyzer.studio.event_times import times_outside_video
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import PhysicalAction, PhysicalEvent
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_aligner import align_protocol
from video_analyzer.studio.spatial_coords import EventPlace

VIDEO_START = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
HOME_WHITE = StudioCapColors(home_cap_color="white", guest_cap_color="blue", source="protocol")
HOME_BLUE = StudioCapColors(home_cap_color="blue", guest_cap_color="white", source="hint")
CONTEXT = studio_context()
PROFILE = CONTEXT.profile


def assemble(
    match: AlignedMatch,
    periods: MatchPeriods,
    project: StudioProject | None = None,
    colors: StudioCapColors = HOME_WHITE,
    context: AnalysisContext = CONTEXT,
) -> list[DraftEntry]:
    assembler = DraftAssembler(project or studio_project(), colors, context, periods, VIDEO_START)
    return assembler.assemble(match)


def aligned(
    rows: Sequence[Any],
    *extra: PhysicalEvent,
    without: Sequence[int] = (),
    written: Sequence[Any] | None = None,
) -> Any:
    """Return the aligned match of a full recording and its periods.

    ``written`` are the rows of the protocol, if they differ from what happened.
    """
    filmed = film(rows)
    periods = periods_of(filmed)
    match = align_protocol(
        protocol_of(written or rows),
        timeline_of(filmed, *extra, without=without),
        periods,
        NOMINAL_SEC,
        PROFILE,
    )
    return match, periods


def seen_only(*events: PhysicalEvent, anchors: Sequence[Any] = ()) -> AlignedMatch:
    return AlignedMatch(rows=[], events=list(events), anchors=list(anchors))


def named(
    entries: Sequence[DraftEntry], definition_id: UUID, side: str | None = None
) -> list[DraftEntry]:
    return [
        entry
        for entry in entries
        if entry.event.event_definition_id == definition_id
        and side in (None, entry.event.team_side)
    ]


def only(entries: Sequence[DraftEntry], definition_id: UUID, side: str | None = None) -> DraftEntry:
    (entry,) = named(entries, definition_id, side)
    return entry


# --------------------------------------------------------------------- protocol


def test_every_goal_of_the_protocol_counts_for_both_teams() -> None:
    match, periods = aligned(CLEAN_ROWS)

    entries = assemble(match, periods)

    goals = [entry for entry in entries if entry.event.action_code == "Г"]
    scored = [entry.event for entry in goals if entry.event.source == "protocol"]
    conceded = {e.event.id: e.event for e in goals if e.event.source == "protocol_mirrored"}
    assert len(scored) == len(conceded) == 10
    for goal in scored:
        mirrored = conceded[goal.mirrored_event_id]
        assert mirrored.mirrored_event_id == goal.id
        assert {goal.team_side, mirrored.team_side} == {"home", "guest"}
        assert mirrored.normalized_match_time_sec == goal.normalized_match_time_sec
        assert mirrored.video_time_sec == goal.video_time_sec
        assert goal.is_normalized_time_locked
        assert mirrored.is_normalized_time_locked


def test_a_match_that_does_not_track_conceded_goals_has_none() -> None:
    match, periods = aligned([(1, "7:10", "white", 2, "Г")])
    catalog = [
        definition
        for definition in CONTEXT.event_catalog
        if definition.event_definition_id != wp.GOAL_CONCEDED
    ]

    entries = assemble(match, periods, context=replace(CONTEXT, event_catalog=tuple(catalog)))

    (goal,) = entries
    assert goal.event.event_definition_id == wp.GOAL
    assert goal.event.mirrored_event_id is None


def test_protocol_rows_become_locked_events_of_the_right_kind() -> None:
    match, periods = aligned(CLEAN_ROWS)

    entries = assemble(match, periods)

    rows = {
        entry.event.protocol_row_index: entry
        for entry in entries
        if entry.event.source == "protocol"
    }
    names = {CLEAN_ROWS[index][4]: entry.event.event_name for index, entry in rows.items()}
    assert names == {
        "Г": "Goal",
        "В": "Exclusion",
        "П": "Penalty Committed",
        "НР": "Penalty Missed",
        "ТА": "Timeout",
        "ВЗ": "Red Card",
    }
    # A yellow card has no event in TTA.
    assert set(range(len(CLEAN_ROWS))) - rows.keys() == {19}
    exclusion = rows[0]
    assert exclusion.event.normalized_match_time_sec == 0
    assert exclusion.event.event_confidence == 1.0
    assert exclusion.evidence.protocol_lineup_id == lineup_id(1, 4)
    assert rows[9].event.is_team_event
    assert rows[9].evidence.protocol_lineup_id is None
    assert rows[9].evidence.event_review_reasons == []


def test_events_are_in_match_order_even_when_the_video_misses_some() -> None:
    filmed = film(CLEAN_ROWS)
    # The recording of the second period stops early, and nobody filmed the last one.
    cut_sec = filmed[1].time_of(3) - filmed[0].end_sec - 20.0
    periods = match_periods(
        (1, filmed[0].end_sec), (2, cut_sec), (3, filmed[2].end_sec - filmed[2].start_sec)
    )
    shift = filmed[2].start_sec - filmed[0].end_sec - cut_sec
    timeline = PhysicalTimeline(
        events=[*filmed[0].events()],
        anchors=[
            *filmed[0].anchors(),
            anchor(filmed[1].start_sec, PERIOD_START, 2),
            anchor(filmed[2].start_sec - shift, PERIOD_START, 3),
            anchor(filmed[2].end_sec - shift, PERIOD_END, 3),
        ],
    )
    match = align_protocol(protocol_of(CLEAN_ROWS), timeline, periods, NOMINAL_SEC, PROFILE)

    entries = assemble(match, periods)

    order = [
        entry.event.protocol_row_index for entry in entries if entry.event.source == "protocol"
    ]
    assert order == sorted(order)
    stamps = [entry.event.event_timestamp for entry in entries]
    assert all(first <= second for first, second in pairwise(stamps))
    outside = [entry for entry in entries if entry.event.video_time_sec is None]
    assert {entry.event.period_number for entry in outside} == {2, 4}
    for entry in outside:
        assert entry.evidence.event_review_reasons == ["OUTSIDE_VIDEO_COVERAGE"]
        assert entry.event.normalized_match_time_sec is not None
        assert entry.event.is_normalized_time_locked


def test_an_estimated_time_is_flagged_on_both_events_of_a_goal() -> None:
    match, periods = aligned(CLEAN_ROWS[:5], without=[1])
    match.rows[1] = PlacedRow(match.rows[1].row, Placement.INTERPOLATED, 60.0)

    entries = assemble(match, periods)

    pair = [entry for entry in entries if entry.event.protocol_row_index == 1]
    assert [entry.evidence.event_review_reasons for entry in pair] == [
        ["PROTOCOL_TIME_INTERPOLATED"]
    ] * 2
    assert all(entry.evidence.event_needs_review for entry in pair)


def test_an_unknown_player_and_an_illegible_clock_need_a_review() -> None:
    first = (1, "7:10", "white", None, "В")
    match, periods = aligned(
        [first, (1, "5:00", "blue", 7, "В")], written=[first, (1, "", "blue", 7, "В")]
    )

    entries = assemble(match, periods)

    unnamed = only(entries, wp.EXCLUSION, "home")
    assert "PROTOCOL_PLAYER_UNRESOLVED" in unnamed.evidence.event_review_reasons
    assert unnamed.evidence.protocol_lineup_id is None
    unclear = only(entries, wp.EXCLUSION, "guest")
    assert "PROTOCOL_CLOCK_UNREADABLE" in unclear.evidence.event_review_reasons
    assert unclear.event.normalized_match_time_sec is None
    assert not unclear.event.is_normalized_time_locked


def test_the_video_adds_who_earned_a_penalty_and_who_saved_it() -> None:
    match, periods = aligned([(1, "6:20", "white", 6, "П"), (1, "6:20", "blue", 8, "НР")])

    entries = assemble(match, periods)

    committed = only(entries, wp.PENALTY_COMMITTED, "home")
    earned = only(entries, wp.PENALTY_EARNED, "guest")
    saved = only(entries, wp.SAVE, "home")
    missed = only(entries, wp.PENALTY_MISSED, "guest")
    assert committed.event.mirrored_event_id == earned.event.id
    assert missed.event.mirrored_event_id == saved.event.id
    for entry in (earned, saved):
        assert entry.event.source == "visual"
        assert entry.event.is_normalized_time_locked
        assert entry.event.protocol_row_index is None
    assert earned.event.normalized_match_time_sec == 100


def _seen_row(row: Row, event: PhysicalEvent | None, time_sec: float | None = 60.0) -> AlignedMatch:
    """Return a match whose only row has this event in the video."""
    (placed,) = _placed([row], [time_sec])
    return AlignedMatch(rows=[replace(placed, event=event)], events=[], anchors=[])


@pytest.mark.parametrize(
    ("code", "foul_id", "earned_id"),
    [
        ("В", wp.EXCLUSION, wp.EXCLUSION_EARNED),
        ("П", wp.PENALTY_COMMITTED, wp.PENALTY_EARNED),
    ],
)
def test_every_foul_of_the_protocol_is_earned_by_the_other_team(
    code: str, foul_id: UUID, earned_id: UUID
) -> None:
    entries = assemble(_seen_row((1, "7:10", "white", 6, code), None), match_periods((1, 600.0)))

    assert len(entries) == 2
    foul, earned = only(entries, foul_id, "home"), only(entries, earned_id, "guest")
    assert (foul.event.source, earned.event.source) == ("protocol", "visual")
    assert foul.event.mirrored_event_id == earned.event.id
    assert earned.event.mirrored_event_id == foul.event.id
    # It does not belong to the row, so it can be deleted without the foul.
    assert (earned.event.protocol_row_index, earned.event.action_code) == (None, None)
    assert earned.evidence.protocol_lineup_id is None
    for name in (
        "period_number",
        "video_time_sec",
        "event_timestamp",
        "normalized_match_time_sec",
        "is_normalized_time_locked",
    ):
        assert getattr(earned.event, name) == getattr(foul.event, name)
    assert earned.event.is_normalized_time_locked
    assert earned.evidence.event_needs_review
    assert "PROTOCOL_EARNED_FOUL_DEFAULT" in earned.evidence.event_review_reasons
    assert "PROTOCOL_EARNED_FOUL_DEFAULT" not in foul.evidence.event_review_reasons


def test_an_earned_foul_keeps_the_player_whom_the_video_shows() -> None:
    event = physical(
        PhysicalAction.EXCLUSION,
        "white",
        58.0,
        second=OTHER_BOX,
        confidence=0.7,
        goal_side="left",
        tracked_attack_direction="right",
        orientation_defended_side="left",
        orientation_period_number=1,
    )
    event = replace(event, place=EventPlace(location=(20.0, 30.0)))

    entries = assemble(_seen_row((1, "7:10", "white", 6, "В"), event), match_periods((1, 600.0)))

    foul, earned = only(entries, wp.EXCLUSION), only(entries, wp.EXCLUSION_EARNED)
    assert earned.event.actor_bbox_normalized == OTHER_BOX
    assert earned.event.event_confidence == 0.7
    assert earned.evidence.has_spatial_hint
    assert earned.evidence.actor_time_sec == 58.0
    assert (earned.evidence.goal_side, earned.evidence.attack_direction) == ("left", "left")
    assert earned.evidence.defended_side == "right"
    # Somebody was fouled, but the protocol does not confirm who.
    assert earned.evidence.event_needs_review
    assert "PROTOCOL_EARNED_FOUL_DEFAULT" not in earned.evidence.event_review_reasons
    assert (foul.event.location_x, foul.event.location_y) == (20.0, 30.0)
    assert (earned.event.location_x, earned.event.location_y) == (80.0, 70.0)


def test_an_exclusion_seen_without_a_fouled_player_is_earned_by_default() -> None:
    event = physical(PhysicalAction.EXCLUSION, "white", 60.0)

    entries = assemble(_seen_row((1, "7:10", "white", 6, "В"), event), match_periods((1, 600.0)))

    earned = only(entries, wp.EXCLUSION_EARNED, "guest")
    assert earned.event.actor_bbox_normalized is None
    assert not earned.evidence.has_spatial_hint
    assert earned.evidence.event_review_reasons[-1] == "PROTOCOL_EARNED_FOUL_DEFAULT"


@pytest.mark.parametrize("code", ["В", "П"])
def test_nobody_earns_a_foul_that_the_video_does_not_show(code: str) -> None:
    rows = [(1, "7:10", "white", 2, code), (2, "8:00", "blue", 3, "ТА")]
    match = AlignedMatch(rows=_placed(rows, [None, 0.0]), events=[], anchors=[])

    entries = assemble(match, match_periods((2, 600.0)))

    assert [entry.event.source for entry in entries] == ["protocol", "protocol"]
    assert entries[0].event.mirrored_event_id is None


@pytest.mark.parametrize("code", ["ВЗ", "БЗ", "ЧК", "ТА"])
def test_other_rows_earn_the_other_team_nothing(code: str) -> None:
    entries = assemble(_seen_row((1, "7:10", "white", 6, code), None), match_periods((1, 600.0)))

    assert [entry.event.source for entry in entries] == ["protocol"]


def test_a_match_that_does_not_track_earned_fouls_has_none() -> None:
    kept = [d for d in CONTEXT.event_catalog if d.event_definition_id != wp.EXCLUSION_EARNED]
    context = replace(CONTEXT, event_catalog=kept)

    entries = assemble(
        _seen_row((1, "7:10", "white", 6, "В"), None), match_periods((1, 600.0)), context=context
    )

    assert [entry.event.event_definition_id for entry in entries] == [wp.EXCLUSION]
    assert entries[0].event.mirrored_event_id is None


@pytest.mark.parametrize(
    ("side", "expected"), [("home", "Exclusion"), ("guest", "Exclusion Earned")]
)
def test_a_single_team_gets_its_side_of_a_protocol_foul(side: str, expected: str) -> None:
    project = studio_project(mode="single_team", single_team_side=side)

    entries = assemble(
        _seen_row((1, "7:10", "white", 6, "В"), None), match_periods((1, 600.0)), project
    )

    (entry,) = entries
    assert entry.event.event_name == expected
    assert entry.event.mirrored_event_id is None


def test_an_assumed_foul_does_not_cast_doubt_on_other_players() -> None:
    row = (1, "7:10", "white", 6, "В")
    steal = physical(PhysicalAction.STEAL, "blue", 60.4)
    assumed, shown = (
        _seen_row(row, None),
        _seen_row(row, physical(PhysicalAction.EXCLUSION, "white", 60.0, second=OTHER_BOX)),
    )

    def is_doubtful(match: AlignedMatch) -> bool:
        match.events.append(steal)
        entries = assemble(match, match_periods((1, 600.0)))
        return only(entries, wp.STEAL).evidence.conflicting_event_nearby

    assert not is_doubtful(assumed)
    assert is_doubtful(shown)


def test_boxes_from_before_the_whistle_keep_their_own_time() -> None:
    match, periods = aligned([(1, "6:20", "white", 6, "П"), (1, "6:20", "blue", 8, "НР")])
    foul_sec, throw_sec = 100.0, 112.0
    for index, seen_sec in enumerate((foul_sec, throw_sec)):
        event = physical(
            PhysicalAction.PENALTY_FOUL if index == 0 else PhysicalAction.PENALTY_SAVED,
            "white" if index == 0 else "blue",
            seen_sec,
        )
        # The referee whistles half a second after the foul.
        time_sec = seen_sec + (0.5 if index == 0 else 0.0)
        match.rows[index] = replace(match.rows[index], video_time_sec=time_sec, event=event)

    entries = assemble(match, periods)

    for name, side in ((wp.PENALTY_COMMITTED, "home"), (wp.PENALTY_EARNED, "guest")):
        foul = only(entries, name, side)
        assert foul.event.video_time_sec == foul_sec + 0.5
        assert foul.evidence.actor_time_sec == foul_sec
    for name, side in ((wp.PENALTY_MISSED, "guest"), (wp.SAVE, "home")):
        throw = only(entries, name, side)
        assert throw.event.video_time_sec == throw_sec
        assert throw.evidence.actor_time_sec is None


def test_a_row_without_a_team_is_left_out_with_a_warning() -> None:
    match, periods = aligned(
        [(1, "7:10", None, None, "ТА"), (1, "5:00", "white", 2, "Г")], without=[0]
    )

    entries = assemble(match, periods)

    assert named(entries, wp.TIMEOUT) == []
    assert any("Left out protocol row 1" in warning for warning in match.warnings)


# --------------------------------------------------------------------- video


def test_a_save_and_its_shot_are_two_sides_of_one_action() -> None:
    shot = physical(PhysicalAction.SHOT_SAVED, "white", 30.0, second=OTHER_BOX)

    entries = assemble(seen_only(shot), match_periods((1, 600.0)))

    attempt, save = only(entries, wp.SHOT_ON_GOAL, "home"), only(entries, wp.SAVE, "guest")
    assert attempt.event.mirrored_event_id == save.event.id
    assert attempt.event.actor_bbox_normalized == ACTOR_BOX
    assert save.event.actor_bbox_normalized == OTHER_BOX
    assert save.event.event_timestamp == VIDEO_START + timedelta(seconds=30)
    assert save.event.cap_color == "blue"
    assert not save.event.is_normalized_time_locked
    assert save.event.normalized_match_time_sec is None


def test_an_exclusion_is_only_earned_by_a_fouled_player() -> None:
    fouled = physical(PhysicalAction.EXCLUSION, "blue", 60.0, second=OTHER_BOX)
    technical = physical(PhysicalAction.EXCLUSION, "blue", 90.0)

    entries = assemble(seen_only(fouled, technical), match_periods((1, 600.0)))

    assert len(named(entries, wp.EXCLUSION, "guest")) == 2
    earned = only(entries, wp.EXCLUSION_EARNED, "home")
    assert earned.event.video_time_sec == 60.0
    assert earned.event.actor_bbox_normalized == OTHER_BOX


def test_a_post_does_not_make_a_save() -> None:
    entries = assemble(
        seen_only(physical(PhysicalAction.SHOT_POST, "white", 30.0)), match_periods((1, 600.0))
    )

    assert [entry.event.event_name for entry in entries] == ["Shot on Goal"]
    assert entries[0].event.mirrored_event_id is None


def test_a_doubtful_team_has_to_be_reviewed() -> None:
    certain, disputed = (physical(PhysicalAction.STEAL, "white", time) for time in (30.0, 60.0))
    disputed.is_team_disputed = True

    first, second = assemble(seen_only(certain, disputed), match_periods((1, 600.0)))

    assert (first.evidence.event_needs_review, first.evidence.event_review_reasons) == (False, [])
    assert second.evidence.event_needs_review
    assert second.evidence.event_review_reasons == ["ACTING_TEAM_UNCERTAIN"]


def test_the_cap_colors_decide_about_the_team() -> None:
    shot = physical(PhysicalAction.SHOT_BLOCKED, "white", 30.0)

    entries = assemble(seen_only(shot), match_periods((1, 600.0)), colors=HOME_BLUE)

    assert only(entries, wp.SHOT_BLOCKED).event.team_side == "guest"
    assert only(entries, wp.FIELD_BLOCK).event.team_side == "home"


def test_the_blue_team_attacks_the_goal_that_the_white_one_defends() -> None:
    shot = physical(
        PhysicalAction.SHOT_SAVED,
        "white",
        30.0,
        goal_side="right",
        tracked_attack_direction="right",
        orientation_defended_side="left",
        orientation_period_number=1,
    )

    entries = assemble(seen_only(shot), match_periods((1, 600.0)))

    attempt = only(entries, wp.SHOT_ON_GOAL).evidence
    save = only(entries, wp.SAVE).evidence
    assert (attempt.goal_side, attempt.attack_direction, attempt.defended_side) == (
        "right",
        "right",
        "left",
    )
    assert (save.goal_side, save.attack_direction, save.defended_side) == ("right", "left", "right")


@pytest.mark.parametrize(
    ("side", "expected"),
    [("home", ["Shot on Goal", "Exclusion Earned"]), ("guest", ["Save", "Exclusion"])],
)
def test_a_single_team_project_only_keeps_its_own_events(side: str, expected: list[str]) -> None:
    project = studio_project(mode="single_team", single_team_side=side)
    events = [
        physical(PhysicalAction.SHOT_SAVED, "white", 30.0),
        physical(PhysicalAction.EXCLUSION, "blue", 60.0, second=OTHER_BOX),
    ]

    entries = assemble(seen_only(*events), match_periods((1, 600.0)), project)

    assert [entry.event.event_name for entry in entries] == expected
    assert {entry.event.team_side for entry in entries} == {side}
    assert all(entry.event.mirrored_event_id is None for entry in entries)


def test_a_single_team_project_works_without_the_other_lineup() -> None:
    project = studio_project(studio_snapshot=studio_payload(guestLineup=[]))
    match, periods = aligned(CLEAN_ROWS)

    entries = assemble(match, periods, project)

    assert project.single_team_side == "home"
    assert {entry.event.team_side for entry in entries} == {"home"}
    assert len(named(entries, wp.GOAL)) == 6
    assert len(named(entries, wp.GOAL_CONCEDED)) == 4


def test_an_action_without_a_team_is_left_out_with_a_warning() -> None:
    match = seen_only(physical(PhysicalAction.STEAL, None, 30.0))

    assert assemble(match, match_periods((1, 600.0))) == []
    assert len(match.warnings) == 1
    assert "Left out" in match.warnings[0]


def test_close_events_of_one_team_are_marked() -> None:
    match = seen_only(
        physical(PhysicalAction.STEAL, "white", 30.0),
        physical(PhysicalAction.TURNOVER, "white", 30.4),
        physical(PhysicalAction.SHOT_MISSED, "blue", 30.6),
        physical(PhysicalAction.STEAL, "white", 40.0),
    )

    entries = assemble(match, match_periods((1, 600.0)))

    assert [entry.evidence.conflicting_event_nearby for entry in entries] == [
        True,
        True,
        False,
        False,
    ]


# --------------------------------------------------------------------- goal links


def _goal_after_assist(anchors: Sequence[Any]) -> AlignedMatch:
    return seen_only(
        physical(PhysicalAction.ASSIST, "white", 28.0),
        physical(PhysicalAction.GOAL, "white", 30.0),
        anchors=anchors,
    )


def test_the_action_before_a_goal_refers_to_the_goal() -> None:
    anchors = [
        anchor(0.0, PERIOD_START),
        anchor(30.5, STOPPAGE_START, reason=StoppageReason.GOAL),
        anchor(70.0, STOPPAGE_END),
        anchor(600.0, PERIOD_END),
    ]

    entries = assemble(_goal_after_assist(anchors), match_periods((1, 600.0)))

    assist, goal = only(entries, wp.ASSIST), only(entries, wp.GOAL)
    assert assist.event.is_lead_to_goal
    assert assist.event.leads_to_event_id == goal.event.id
    assert not goal.event.is_lead_to_goal


def test_an_estimated_goal_has_no_causes() -> None:
    match, periods = aligned([(1, "7:10", "white", 2, "Г")])
    placed = match.rows[0]
    match.rows[0] = PlacedRow(placed.row, Placement.INTERPOLATED, placed.video_time_sec)
    match.events = [physical(PhysicalAction.ASSIST, "white", placed.video_time_sec - 2.0)]

    entries = assemble(match, periods)

    assert not only(entries, wp.ASSIST).event.is_lead_to_goal


# --------------------------------------------------------------------- without a protocol


def test_without_a_protocol_every_goal_stays_and_doubtful_ones_are_flagged() -> None:
    timeline = PhysicalTimeline(
        events=[
            physical(PhysicalAction.GOAL, "white", 30.0),
            physical(PhysicalAction.GOAL, "blue", 200.0),
        ],
        anchors=[
            anchor(0.0, PERIOD_START),
            anchor(30.5, STOPPAGE_START, reason=StoppageReason.GOAL),
            anchor(70.0, STOPPAGE_END),
            anchor(600.0, PERIOD_END),
        ],
    )

    match = match_without_protocol(timeline, PROFILE)
    entries = assemble(match, match_periods((1, 600.0)))

    assert match.rows == []
    assert match.dropped_false_goals == 0
    assert not only(entries, wp.GOAL, "home").evidence.event_needs_review
    assert only(entries, wp.GOAL, "guest").evidence.event_needs_review
    assert only(entries, wp.GOAL_CONCEDED, "home").evidence.event_needs_review


def test_actions_during_a_stoppage_are_dropped() -> None:
    match = seen_only(
        physical(PhysicalAction.STEAL, "white", 20.0),
        physical(PhysicalAction.SHOT_MISSED, "white", 50.0),
        physical(PhysicalAction.RED_CARD, "blue", 55.0),
        physical(PhysicalAction.STEAL, "blue", 90.0),
        anchors=[
            anchor(0.0, PERIOD_START),
            anchor(30.5, STOPPAGE_START, reason=StoppageReason.TIMEOUT),
            anchor(80.0, STOPPAGE_END),
            anchor(600.0, PERIOD_END),
        ],
    )

    drop_dead_time_events(match)

    assert [event.video_time_sec for event in match.events] == [20.0, 55.0, 90.0]
    assert match.warnings


# --------------------------------------------------------------------- times and candidates


def _placed(rows: Sequence[Any], times: Sequence[float | None]) -> list[PlacedRow]:
    return [
        PlacedRow(row, Placement.OUTSIDE if time is None else Placement.MATCHED, time)
        for row, time in zip(protocol_of(rows).events, times, strict=True)
    ]


ROWS = [
    (1, "7:00", "white", 2, "В"),
    (1, "5:00", "blue", 3, "В"),
    (1, "4:00", "white", 4, "В"),
    (1, "2:00", "blue", 5, "В"),
]


def test_missing_events_go_where_the_recording_misses_them() -> None:
    periods = match_periods((1, 200.0), (1, 300.0))

    late_start = times_outside_video(_placed(ROWS, [None, None, 120.0, 300.0]), periods, [120.0])
    gap = times_outside_video(_placed(ROWS, [50.0, None, None, 300.0]), periods, [50.0, 300.0])
    early_end = times_outside_video(_placed(ROWS, [50.0, 90.0, 120.0, None]), periods, [120.0])

    assert late_start == pytest.approx({0: 0.001, 1: 0.002})
    assert gap == pytest.approx({1: 199.998, 2: 199.999})
    assert early_end == pytest.approx({3: 499.999})


def test_missing_events_never_pass_a_seen_one() -> None:
    periods = match_periods((1, 200.0), (1, 300.0))
    placed = _placed(ROWS, [199.9995, None, None, 300.0])

    times = times_outside_video(placed, periods, [199.9995, 300.0])

    assert 199.9995 < times[1] < times[2] < 200.0


def test_a_period_without_a_recording_lies_between_its_neighbours() -> None:
    periods = match_periods((2, 200.0), (4, 300.0))
    rows = [(1, "7:00", "white", 2, "В"), (3, "5:00", "blue", 3, "В")]

    times = times_outside_video(_placed(rows, [None, None]), periods, [])

    assert times == pytest.approx({0: -0.001, 1: 199.999})


@pytest.mark.parametrize(
    ("recorded", "row_periods", "times", "expected"),
    [
        # The first recording begins with an event of its period.
        ([(2, 300.0)], [1, 1, 2], [None, None, 0.0], {0: -0.002, 1: -0.001}),
        ([(1, 200.0), (3, 300.0)], [1, 2, 3], [90.0, None, 200.0], {1: 199.999}),
        ([(1, 200.0)], [1, 1], [None, 0.0], {0: -0.001}),
        # The last recording ends with an event of its period.
        ([(1, 200.0)], [1, 1, 1], [200.0, None, None], {1: 200.001, 2: 200.002}),
        ([(1, 200.0)], [1, 2], [200.0, None], {1: 200.001}),
        # A recording ends with an event, and there is still one before the next recording.
        ([(1, 200.0), (3, 300.0)], [1, 2, 3], [200.0, None, 260.0], {1: 200.001}),
        ([(1, 200.0), (2, 300.0)], [1, 1, 2], [200.0, None, 260.0], {1: 200.001}),
    ],
)
def test_missing_events_stay_in_order_at_the_edges_of_a_recording(
    recorded: list[tuple[int, float]],
    row_periods: list[int],
    times: list[float | None],
    expected: dict[int, float],
) -> None:
    rows = [
        (period, f"{7 - index}:00", "white", 2, "В") for index, period in enumerate(row_periods)
    ]
    shown = [time_sec for time_sec in times if time_sec is not None]

    missing = times_outside_video(_placed(rows, times), match_periods(*recorded), shown)

    assert missing == pytest.approx(expected)
    in_match_order = [missing.get(index, time_sec) for index, time_sec in enumerate(times)]
    assert all(first < second for first, second in pairwise(in_match_order))


def test_missing_events_come_after_everything_that_the_video_shows() -> None:
    periods = match_periods((1, 200.0))
    rows = [
        (1, "5:00", "white", 2, "В"),
        (1, "0:10", "white", 4, "В"),
        (2, "7:00", "blue", 3, "В"),
    ]

    # The last thing in the video is an action that no protocol contains.
    times = times_outside_video(_placed(rows, [90.0, None, None]), periods, [90.0, 200.0])

    assert times == pytest.approx({1: 200.001, 2: 200.002})


def test_a_period_that_nobody_recorded_comes_before_the_first_event_of_the_video() -> None:
    rows = [(1, "7:10", "white", 2, "В"), (2, "8:00", "blue", 3, "В")]
    match = AlignedMatch(rows=_placed(rows, [None, 0.0]), events=[], anchors=[])

    entries = assemble(match, match_periods((2, 600.0)))

    missing, first = named(entries, wp.EXCLUSION)
    assert (missing.event.protocol_row_index, first.event.protocol_row_index) == (0, 1)
    assert (missing.event.video_time_sec, first.event.video_time_sec) == (None, 0.0)
    assert first.event.event_timestamp == VIDEO_START
    assert missing.event.event_timestamp < VIDEO_START


def test_a_draft_event_can_be_judged_like_a_single_team_event() -> None:
    shot = physical(PhysicalAction.SHOT_SAVED, "white", 30.0, needs_review=True)
    shot.candidate.review_reasons.append("SOME_DOUBT")
    entries = assemble(seen_only(shot), match_periods((1, 600.0)))
    save = only(entries, wp.SAVE)

    candidate = candidate_of(save, index_catalog(CONTEXT.event_catalog))

    assert candidate.event_id == save.event.id
    assert candidate.definition.name == "Save"
    assert candidate.video_time_sec == 30.0
    assert candidate.acting_team == "tracked"
    assert candidate.needs_review
    assert candidate.review_reasons == ["SOME_DOUBT"]
    assert candidate.cap_color_hint is None
