"""Tests of the players in the water and of who performed each event (#279)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.cap_ocr_support import gemini_reply
from tests.protocol_support import lineup_id, studio_payload, studio_snapshot
from tests.studio_analysis_support import ACTOR_BOX, presence, studio_context, studio_project
from tests.support import with_penalty_duration
from video_analyzer.pass2.goalkeeper_attribution import GOALKEEPER_CANDIDATE_SCORE
from video_analyzer.sport import WaterPoloProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.active_roster import ActiveRoster, MatchMoment, PlayerStatus
from video_analyzer.studio.attribution import AttributionReport, StudioAttributor
from video_analyzer.studio.draft_entry import DraftEntry, index_catalog
from video_analyzer.studio.draft_models import (
    OffCameraSubstitutionReason,
    StudioActorEvidence,
    StudioCapColors,
    StudioDraftEvent,
    StudioEventEvidence,
)
from video_analyzer.studio.match_clock import PeriodClock
from video_analyzer.studio.project_models import StudioPeriodGoalkeepers, StudioProject
from video_analyzer.studio.protocol_models import GUEST, HOME, TeamSide
from video_analyzer.studio.team_context import team_context

KICK_OFF = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
COLORS = StudioCapColors(home_cap_color="white", guest_cap_color="blue", source="protocol")
CATALOG = index_catalog(studio_context().event_catalog)
CLOCKS = {
    1: PeriodClock(0.0, 600.0, ((200.0, 260.0),)),
    2: PeriodClock(600.0, 1200.0),
}
SURE = StudioActorEvidence(
    match_score=0.95, team_class="tracked", runner_up_margin=0.6, has_ball_evidence=True
)
HOME_GOALKEEPERS = (1, 13)
STARTING_SEVEN = (1, 2, 3, 4, 5, 6, 7)


def home(number: int) -> UUID:
    return lineup_id(1, number)


def guest(number: int) -> UUID:
    return lineup_id(2, number)


def in_water(*numbers: int, side_digit: int = 1, until: float = 600.0) -> list[Any]:
    """Return the presences of players from the start of the first period."""
    return [presence(lineup_id(side_digit, number), 0.0, until) for number in numbers]


def entry(
    definition_id: UUID,
    time_sec: float | None,
    side: TeamSide = HOME,
    *,
    period: int = 1,
    clean_sec: int | None = None,
    player: UUID | None = None,
    cap: int | None = None,
    order_sec: float | None = None,
    leads_to: DraftEntry | None = None,
    source: str | None = None,
    catalog: Mapping[EventDefinitionId, EventDefinition] = CATALOG,
    **evidence: Any,
) -> DraftEntry:
    """Return an event: of the protocol with a ``player``, or with a clear reading of a ``cap``."""
    definition = catalog[EventDefinitionId(definition_id)]
    is_protocol = player is not None or source == "protocol"
    event = StudioDraftEvent(
        id=uuid4(),
        event_definition_id=definition_id,
        prompt_code=definition.prompt_code,
        event_name=definition.name,
        is_positive=definition.is_positive,
        is_shot=definition.is_shot,
        is_team_event=definition.is_team_event,
        period_number=period,
        video_time_sec=time_sec,
        event_timestamp=KICK_OFF + timedelta(seconds=order_sec or time_sec or 0.0),
        normalized_match_time_sec=clean_sec,
        is_normalized_time_locked=clean_sec is not None,
        actor_bbox_normalized=ACTOR_BOX,
        event_confidence=0.95,
        team_side=side,
        team_id=uuid4(),
        cap_color=COLORS.color_of(side),
        source=source or ("protocol" if is_protocol else "visual"),
        action_code="В" if is_protocol else None,
        leads_to_event_id=leads_to.event.id if leads_to else None,
        is_lead_to_goal=leads_to is not None,
    )
    reading: dict[str, Any] = {}
    if cap is not None:
        reading = {
            "raw_response": gemini_reply(cap, 0.95, COLORS.color_of(side)),
            "actor": SURE,
            "has_spatial_hint": True,
        }
    values = {"event_id": event.id, "protocol_lineup_id": player} | reading | evidence
    return DraftEntry(event, StudioEventEvidence(**values))


def attribute(
    entries: Sequence[DraftEntry],
    project: StudioProject | None = None,
    clocks: Mapping[int, PeriodClock] = CLOCKS,
    **project_values: Any,
) -> AttributionReport:
    match = project or studio_project(**project_values)
    contexts = {side: team_context(match.studio_snapshot, side, COLORS) for side in (HOME, GUEST)}
    return StudioAttributor(match, contexts, clocks).attribute(entries)


def candidate_ids(item: DraftEntry) -> list[UUID]:
    return [candidate.match_lineup_id for candidate in item.event.candidate_lineup_ids]


# --------------------------------------------------------------------- players in the water


def roster(presences: Sequence[Any] = (), max_personal_fouls: int | None = 3) -> ActiveRoster:
    snapshot = studio_project().studio_snapshot
    return ActiveRoster(
        {HOME: snapshot.home_lineup, GUEST: snapshot.guest_lineup},
        presences,
        CLOCKS,
        exclusion_sec=18.0,
        max_personal_fouls=max_personal_fouls,
    )


def at(time_sec: float | None, period: int = 1, clean_sec: float | None = None) -> MatchMoment:
    return MatchMoment(period, KICK_OFF + timedelta(seconds=time_sec or 0.0), time_sec, clean_sec)


def numbers(players: Sequence[Any]) -> list[int]:
    return [player.number for player in players]


def test_without_presences_the_whole_lineup_may_play() -> None:
    assert len(roster().players(HOME, at(100.0))) == 15


def test_only_players_with_a_presence_are_in_the_water() -> None:
    water = roster([*in_water(1, 2, until=100.0), presence(home(3), 100.0, 300.0)])

    assert numbers(water.players(HOME, at(50.0))) == [1, 2]
    assert numbers(water.players(HOME, at(100.0))) == [1, 2, 3]
    assert numbers(water.players(HOME, at(150.0))) == [3]
    assert water.status(HOME, home(1), at(150.0)) == PlayerStatus.ON_BENCH


def test_a_team_or_a_period_without_presences_is_taken_as_a_whole() -> None:
    water = roster(in_water(1, 2))

    assert len(water.players(GUEST, at(50.0))) == 15
    assert len(water.players(HOME, at(700.0, period=2))) == 15


def test_an_event_that_the_video_does_not_show_may_belong_to_anybody() -> None:
    assert len(roster(in_water(1, 2)).players(HOME, at(None, clean_sec=100.0))) == 15


def test_an_exclusion_lasts_eighteen_seconds_of_play() -> None:
    water = roster()
    water.exclude(home(4), at(190.0))

    # Eight seconds are left when the game stops from 200 to 260 seconds.
    assert water.status(HOME, home(4), at(190.0)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(4), at(230.0)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(267.9)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(268.0)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(5), at(230.0)) == PlayerStatus.ACTIVE


def test_the_match_clock_decides_about_an_exclusion_when_both_times_are_known() -> None:
    water = roster()
    water.exclude(home(4), at(100.0, clean_sec=80))

    assert water.status(HOME, home(4), at(124.0, clean_sec=97.9)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(110.0, clean_sec=98)) == PlayerStatus.ACTIVE


@pytest.mark.parametrize("duration_sec", [15, 22])
def test_an_exclusion_can_have_a_duration_of_its_own(duration_sec: int) -> None:
    water = roster()
    water.exclude(home(4), at(100.0), duration_sec)
    water.exclude(home(5), at(100.0))

    end_sec = 100.0 + duration_sec
    assert water.status(HOME, home(4), at(end_sec - 0.1)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(end_sec)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(5), at(117.9)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(5), at(118.0)) == PlayerStatus.ACTIVE


def test_a_goal_of_the_other_team_ends_an_exclusion() -> None:
    water = roster()
    water.exclude(home(4), at(100.0))
    water.add_goal(HOME, at(105.0))
    water.add_goal(GUEST, at(110.0))

    assert water.status(HOME, home(4), at(106.0)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(110.0)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(111.0)) == PlayerStatus.ACTIVE


def test_winning_the_ball_ends_the_exclusions_of_a_team() -> None:
    water = roster()
    water.exclude(home(4), at(100.0))
    water.exclude(guest(4), at(100.0))
    water.add_possession_change(HOME, at(105.0))

    assert water.status(HOME, home(4), at(105.0)) == PlayerStatus.EXCLUDED
    assert water.status(HOME, home(4), at(105.1)) == PlayerStatus.ACTIVE
    assert water.status(GUEST, guest(4), at(105.1)) == PlayerStatus.EXCLUDED


@pytest.mark.parametrize(
    "change",
    [at(95.0), at(100.0), at(105.0, period=2)],
    ids=["before the exclusion", "at the same time", "in another period"],
)
def test_only_a_later_change_of_possession_ends_an_exclusion(change: MatchMoment) -> None:
    water = roster()
    water.exclude(home(4), at(100.0))
    water.add_possession_change(HOME, change)

    assert water.status(HOME, home(4), at(110.0)) == PlayerStatus.EXCLUDED


def test_an_exclusion_after_a_change_of_possession_is_served() -> None:
    water = roster()
    water.exclude(home(4), at(100.0))
    water.add_possession_change(HOME, at(105.0))
    water.exclude(home(4), at(107.0))

    assert water.status(HOME, home(4), at(106.0)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(4), at(110.0)) == PlayerStatus.EXCLUDED


def test_an_exclusion_without_a_known_length_removes_nobody() -> None:
    water = roster()
    water.exclude(home(4), at(None))
    water.exclude(home(5), at(700.0, period=2))

    assert water.status(HOME, home(4), at(10.0)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(5), at(705.0, period=3)) == PlayerStatus.ACTIVE


def test_a_disqualified_player_never_returns() -> None:
    water = roster()
    water.disqualify(home(4), at(100.0))

    assert water.status(HOME, home(4), at(100.0)) == PlayerStatus.ACTIVE
    assert water.status(HOME, home(4), at(700.0, period=2)) == PlayerStatus.DISQUALIFIED
    assert 4 not in numbers(water.eligible(HOME, at(700.0, period=2)))


def test_the_last_personal_foul_disqualifies() -> None:
    water = roster()
    for time_sec in (100.0, 300.0, 500.0):
        assert water.status(HOME, home(4), at(time_sec)) == PlayerStatus.ACTIVE
        water.add_personal_foul(home(4), at(time_sec))

    assert water.status(HOME, home(4), at(500.1)) == PlayerStatus.DISQUALIFIED


def test_fouls_disqualify_nobody_without_a_limit() -> None:
    water = roster(max_personal_fouls=None)
    for time_sec in (100.0, 200.0, 300.0, 400.0):
        water.add_personal_foul(home(4), at(time_sec))

    assert water.status(HOME, home(4), at(500.0)) == PlayerStatus.ACTIVE


def test_a_match_without_a_foul_limit_can_be_attributed() -> None:
    configuration = studio_payload()["sportConfiguration"] | {"maxPersonalFouls": None}
    fouls = [
        entry(wp.EXCLUSION, time_sec, player=home(5)) for time_sec in (50.0, 100.0, 150.0, 300.0)
    ]
    steal = entry(wp.STEAL, 400.0, cap=5)

    attribute(
        [*fouls, steal],
        presences=in_water(*STARTING_SEVEN),
        studio_snapshot=studio_payload(sportConfiguration=configuration),
    )

    assert steal.event.match_lineup_id == home(5)


# --------------------------------------------------------------------- field players


def test_a_clear_cap_confirms_a_player_in_the_water() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=5)

    attribute([turnover], presences=in_water(*STARTING_SEVEN))

    event = turnover.event
    assert event.match_lineup_id == home(5)
    assert event.resolved_cap_number == 5
    assert event.cap_confidence == 0.95
    assert not event.needs_review
    assert event.review_reasons == []


def test_a_player_on_the_bench_is_not_confirmed() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=9)

    attribute([turnover], presences=in_water(*STARTING_SEVEN))

    assert turnover.event.match_lineup_id is None
    assert turnover.event.needs_review
    assert set(candidate_ids(turnover)) == {home(number) for number in (2, 3, 4, 5, 6, 7)}


def test_nothing_depends_on_an_earlier_attribution() -> None:
    entries = [entry(wp.TURNOVER, 100.0, cap=9), entry(wp.SAVE, 120.0, GUEST)]
    attribute(entries)
    before = [item.event.model_copy(deep=True) for item in entries]

    attribute(entries, presences=in_water(*STARTING_SEVEN))
    assert entries[0].event != before[0]
    attribute(entries)

    assert [item.event for item in entries] == before


def test_an_excluded_player_cannot_act_until_the_exclusion_is_over() -> None:
    during = entry(wp.TURNOVER, 117.9, cap=4)
    after = entry(wp.TURNOVER, 118.0, cap=4)

    attribute([entry(wp.EXCLUSION, 100.0, player=home(4)), during, after])

    assert during.event.match_lineup_id is None
    assert home(4) not in candidate_ids(during)
    assert after.event.match_lineup_id == home(4)


@pytest.mark.parametrize("exclusion_sec", [15, 22])
def test_the_snapshot_tells_when_an_excluded_player_returns(exclusion_sec: int) -> None:
    during = entry(wp.TURNOVER, 100.0 + exclusion_sec - 0.1, cap=4)
    after = entry(wp.TURNOVER, 100.0 + exclusion_sec, cap=4)

    attribute(
        [entry(wp.EXCLUSION, 100.0, player=home(4)), during, after],
        studio_snapshot=with_penalty_duration(studio_snapshot(), exclusion_sec),
    )

    assert during.event.match_lineup_id is None
    assert after.event.match_lineup_id == home(4)


def test_a_foul_without_a_duration_in_the_snapshot_removes_nobody() -> None:
    later = entry(wp.TURNOVER, 101.0, cap=4)

    attribute(
        [entry(wp.EXCLUSION, 100.0, player=home(4)), later],
        studio_snapshot=with_penalty_duration(studio_snapshot(), None),
    )

    assert later.event.match_lineup_id == home(4)


@pytest.mark.parametrize(
    ("definition_id", "side"),
    [
        pytest.param(wp.STEAL, HOME, id="steal"),
        pytest.param(wp.TURNOVER, GUEST, id="turnover"),
        pytest.param(wp.OFFENSIVE_FOUL, GUEST, id="offensive foul"),
        pytest.param(wp.BAD_PASS, GUEST, id="bad pass"),
        pytest.param(wp.BALL_UNDER, GUEST, id="ball under"),
    ],
)
def test_an_excluded_player_returns_when_the_attackers_lose_the_ball(
    definition_id: UUID, side: TeamSide
) -> None:
    before = entry(wp.TURNOVER, 104.0, cap=4)
    after = entry(wp.TURNOVER, 106.0, cap=4)

    attribute(
        [
            entry(wp.EXCLUSION, 100.0, player=home(4)),
            before,
            entry(definition_id, 105.0, side),
            after,
        ]
    )

    assert before.event.match_lineup_id is None
    assert after.event.match_lineup_id == home(4)


@pytest.mark.parametrize(
    ("definition_id", "side"),
    [
        pytest.param(wp.SAVE, HOME, id="save"),
        pytest.param(wp.SHOT_ON_GOAL, GUEST, id="saved shot"),
        pytest.param(wp.SHOT_BLOCKED, GUEST, id="shot blocked"),
        pytest.param(wp.FIELD_BLOCK, HOME, id="field block"),
        pytest.param(wp.MISSED_SHOT, GUEST, id="missed shot"),
        pytest.param(wp.STEAL, GUEST, id="steal of the attackers"),
        pytest.param(wp.TURNOVER, HOME, id="turnover of the short-handed team"),
        pytest.param(wp.OFFENSIVE_FOUL, HOME, id="offensive foul of the short-handed team"),
        pytest.param(wp.BAD_PASS, HOME, id="bad pass of the short-handed team"),
        pytest.param(wp.BALL_UNDER, HOME, id="ball under of the short-handed team"),
    ],
)
def test_an_exclusion_goes_on_while_the_attackers_may_keep_the_ball(
    definition_id: UUID, side: TeamSide
) -> None:
    later = entry(wp.TURNOVER, 110.0, cap=4)

    attribute(
        [entry(wp.EXCLUSION, 100.0, player=home(4)), entry(definition_id, 105.0, side), later]
    )

    assert later.event.match_lineup_id is None
    assert home(4) not in candidate_ids(later)


@pytest.mark.parametrize("is_steal_first", [True, False])
def test_a_steal_at_the_time_of_the_exclusion_does_not_end_it(is_steal_first: bool) -> None:
    exclusion = entry(wp.EXCLUSION, 100.0, player=home(4))
    steal = entry(wp.STEAL, 100.0, cap=5)
    later = entry(wp.TURNOVER, 110.0, cap=4)

    attribute([*([steal, exclusion] if is_steal_first else [exclusion, steal]), later])

    assert later.event.match_lineup_id is None
    assert home(4) not in candidate_ids(later)


def test_personal_fouls_of_all_kinds_count_together() -> None:
    fouls = [
        entry(wp.EXCLUSION, 50.0, player=home(4)),
        entry(wp.PENALTY_COMMITTED, 150.0, player=home(4)),
        entry(wp.EXCLUSION, 300.0, player=home(4)),
    ]
    later = entry(wp.TURNOVER, 500.0, cap=4)

    attribute([*fouls, later])

    assert later.event.match_lineup_id is None
    assert home(4) not in candidate_ids(later)


def test_an_unconfirmed_exclusion_removes_nobody() -> None:
    doubtful = entry(wp.EXCLUSION, 100.0, cap=4)
    later = entry(wp.TURNOVER, 110.0, cap=4)

    attribute([doubtful, later])

    assert doubtful.event.match_lineup_id is None
    assert later.event.match_lineup_id == home(4)


def test_doubts_about_the_event_itself_stay() -> None:
    turnover = entry(
        wp.TURNOVER,
        100.0,
        cap=5,
        event_needs_review=True,
        event_review_reasons=["GOAL_SIDE_UNCLEAR"],
        shot_direction_inconsistent=True,
    )

    attribute([turnover])

    assert turnover.event.needs_review
    assert turnover.event.review_reasons[0] == "GOAL_SIDE_UNCLEAR"
    assert "SHOT_DIRECTION_INCONSISTENT" in turnover.event.review_reasons


def test_an_event_that_pass_2_never_saw_lists_the_players_in_the_water() -> None:
    turnover = entry(wp.TURNOVER, 100.0)

    attribute([turnover], presences=in_water(*STARTING_SEVEN))

    assert turnover.event.match_lineup_id is None
    assert turnover.event.needs_review
    assert len(candidate_ids(turnover)) == 6


def test_an_empty_water_needs_a_review() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=5)

    attribute([turnover], presences=[presence(home(5), 0.0, 50.0)])

    assert turnover.event.match_lineup_id is None
    assert turnover.event.review_reasons == ["NO_ACTIVE_PLAYERS"]


def test_a_stored_reading_of_another_format_is_ignored() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=5)
    turnover.evidence.raw_response = {"confidence": "high"}

    attribute([turnover])

    assert turnover.event.match_lineup_id is None
    assert turnover.event.needs_review


def test_a_player_missing_in_the_protocol_is_proposed_first() -> None:
    exclusion = entry(
        wp.EXCLUSION,
        100.0,
        event_needs_review=True,
        event_review_reasons=["MATCHES_UNPLACED_ROSTER_HINT"],
        hinted_lineup_ids=[home(9)],
    )

    attribute([exclusion])

    assert candidate_ids(exclusion)[0] == home(9)
    assert exclusion.event.match_lineup_id is None
    assert "MATCHES_UNPLACED_ROSTER_HINT" in exclusion.event.review_reasons


def test_presences_of_unknown_players_only_cause_a_warning() -> None:
    turnover = entry(wp.TURNOVER, 100.0, cap=5)

    report = attribute([turnover], presences=[presence(uuid4(), 0.0, 600.0)])

    assert turnover.event.match_lineup_id == home(5)
    assert len(report.warnings) == 1
    assert "1 presences" in report.warnings[0]


# --------------------------------------------------------------------- assists


def test_the_scorer_never_gets_the_assist() -> None:
    goal = entry(wp.GOAL, 102.0, player=home(7))
    assist = entry(wp.ASSIST, 100.0, cap=7, leads_to=goal)
    pass_by_another = entry(wp.ASSIST, 99.0, cap=6, leads_to=goal)

    attribute([assist, goal, pass_by_another])

    assert assist.event.match_lineup_id is None
    assert "ASSIST_SAME_AS_SCORER" in assist.event.review_reasons
    assert home(7) not in candidate_ids(assist)
    assert pass_by_another.event.match_lineup_id == home(6)


def test_an_assist_that_pass_2_found_doubtful_stays_in_review() -> None:
    assist = entry(wp.ASSIST, 100.0, cap=7, assist_same_as_scorer=True)

    attribute([assist])

    assert assist.event.match_lineup_id is None
    assert "ASSIST_SAME_AS_SCORER" in assist.event.review_reasons


# --------------------------------------------------------------------- protocol players


def test_no_reading_overrides_the_protocol() -> None:
    goal = entry(wp.GOAL, 100.0, player=home(7), cap=5)

    attribute([goal])

    assert goal.event.match_lineup_id == home(7)
    assert goal.event.resolved_cap_number == 7
    assert not goal.event.needs_review


@pytest.mark.parametrize(
    ("earlier", "presences", "reason"),
    [
        ([], in_water(*STARTING_SEVEN), OffCameraSubstitutionReason.ON_BENCH),
        (
            [entry(wp.EXCLUSION, 90.0, player=home(9))],
            [],
            OffCameraSubstitutionReason.EXCLUDED,
        ),
        (
            [entry(wp.RED_CARD, 50.0, player=home(9))],
            in_water(*STARTING_SEVEN),
            OffCameraSubstitutionReason.DISQUALIFIED,
        ),
    ],
    ids=["bench", "excluded", "disqualified"],
)
def test_a_protocol_player_who_was_not_in_the_water_is_reported(
    earlier: list[DraftEntry], presences: list[Any], reason: str
) -> None:
    goal = entry(wp.GOAL, 100.0, player=home(9))

    report = attribute([*earlier, goal], presences=presences)

    warning = report.substitution_warnings[-1]
    assert warning.event_id == goal.event.id
    assert warning.reason == reason
    assert (warning.team_side, warning.match_lineup_id, warning.cap_number) == ("home", home(9), 9)
    assert (warning.period_number, warning.video_time_sec) == (1, 100.0)
    assert warning.action_code == "В"
    assert "cap 9" in warning.message
    # The protocol stays right all the same.
    assert goal.event.match_lineup_id == home(9)


def test_nothing_is_reported_for_players_whom_nobody_could_see() -> None:
    outside = entry(wp.GOAL, None, player=home(9), order_sec=100.0)
    in_play = entry(wp.GOAL, 110.0, player=home(2))
    timeout = entry(wp.TIMEOUT, 120.0, source="protocol")

    report = attribute([outside, in_play, timeout], presences=in_water(*STARTING_SEVEN))

    assert report.substitution_warnings == []


# --------------------------------------------------------------------- goalkeepers


def goalkeepers(
    home_keeper: int | None = None, guest_keeper: int | None = None
) -> StudioPeriodGoalkeepers:
    return StudioPeriodGoalkeepers(
        home_goalkeeper_lineup_id=home(home_keeper) if home_keeper else None,
        guest_goalkeeper_lineup_id=guest(guest_keeper) if guest_keeper else None,
    )


@pytest.mark.parametrize("definition_id", [wp.SAVE, wp.GOAL_CONCEDED, wp.GOALKEEPER_ERROR])
def test_the_goalkeeper_of_the_period_gets_the_event(definition_id: UUID) -> None:
    first = entry(definition_id, 100.0)
    second = entry(definition_id, 700.0, period=2)

    attribute([first, second], goalkeepers_by_period={"1": goalkeepers(1), "2": goalkeepers(13)})

    assert first.event.match_lineup_id == home(1)
    assert second.event.match_lineup_id == home(13)
    assert not first.event.needs_review


@pytest.mark.parametrize(
    "foul",
    [
        entry(wp.EXCLUSION, 95.0, player=home(1)),
        entry(wp.RED_CARD, 20.0, player=home(1)),
    ],
    ids=["excluded", "disqualified"],
)
def test_the_other_goalkeeper_replaces_an_excluded_one(foul: DraftEntry) -> None:
    save = entry(wp.SAVE, 100.0)

    attribute([foul, save], goalkeepers_by_period={"1": goalkeepers(1)})

    assert save.event.match_lineup_id == home(13)
    assert save.event.needs_review
    assert "GOALKEEPER_EXCLUDED_OR_DQ" in save.event.review_reasons
    assert candidate_ids(save) == [home(13), home(1)]


def test_an_excluded_goalkeeper_without_a_replacement_leaves_the_event_open() -> None:
    conceded = entry(wp.GOAL_CONCEDED, 100.0)

    attribute(
        [entry(wp.EXCLUSION, 95.0, player=home(1)), conceded],
        goalkeepers_by_period={"1": goalkeepers(1)},
        presences=in_water(*STARTING_SEVEN),
    )

    assert conceded.event.match_lineup_id is None
    assert candidate_ids(conceded) == [home(1)]
    assert conceded.event.review_reasons == ["GOALKEEPER_EXCLUDED_OR_DQ"]


def test_a_goalkeeper_who_came_in_gets_the_event_for_review() -> None:
    save = entry(wp.SAVE, 100.0)

    attribute(
        [save],
        goalkeepers_by_period={"1": goalkeepers(1)},
        presences=in_water(13, 2, 3, 4, 5, 6, 7),
    )

    assert save.event.match_lineup_id == home(13)
    assert save.event.review_reasons == ["GOALKEEPER_NOT_IN_WATER"]


def test_the_period_goalkeeper_stays_when_nobody_else_was_in_goal() -> None:
    save = entry(wp.SAVE, 100.0)

    attribute(
        [save],
        goalkeepers_by_period={"1": goalkeepers(1)},
        presences=in_water(2, 3, 4, 5, 6, 7),
    )

    assert save.event.match_lineup_id == home(1)


def test_the_only_goalkeeper_in_the_water_gets_the_event() -> None:
    save = entry(wp.SAVE, 100.0)

    attribute([save], presences=in_water(13, 2, 3, 4, 5, 6, 7))

    assert save.event.match_lineup_id == home(13)
    assert not save.event.needs_review


def test_two_possible_goalkeepers_need_a_review() -> None:
    save = entry(wp.SAVE, 100.0)

    attribute([save])

    assert save.event.needs_review
    assert set(candidate_ids(save)) == {home(number) for number in HOME_GOALKEEPERS}
    assert "MULTIPLE_GOALKEEPERS_IN_LINEUP" in save.event.review_reasons


def test_a_recent_exclusion_of_the_only_goalkeeper_needs_a_review() -> None:
    save = entry(wp.SAVE, 100.0)

    attribute(
        [entry(wp.EXCLUSION, 95.0, player=home(1)), save], presences=in_water(*STARTING_SEVEN)
    )

    assert save.event.match_lineup_id is None
    assert "GOALKEEPER_RECENTLY_EXCLUDED" in save.event.review_reasons


@pytest.mark.parametrize(
    ("exclusion_sec", "keeper", "reasons"),
    [(22, None, ["GOALKEEPER_RECENTLY_EXCLUDED"]), (15, home(1), []), (None, home(1), [])],
    ids=["longer", "shorter", "default"],
)
def test_the_snapshot_tells_how_long_a_doubtful_exclusion_of_the_goalkeeper_counts(
    exclusion_sec: int | None, keeper: UUID | None, reasons: list[str]
) -> None:
    # The cap reading alone does not confirm the exclusion, so the roster does not know of it.
    exclusion = entry(wp.EXCLUSION, 80.0, cap=1)
    save = entry(wp.SAVE, 100.0)

    attribute(
        [exclusion, save],
        presences=in_water(*STARTING_SEVEN),
        studio_snapshot=with_penalty_duration(studio_snapshot(), exclusion_sec),
    )

    assert exclusion.event.match_lineup_id is None
    assert save.event.match_lineup_id == keeper
    assert save.event.review_reasons == reasons


def suspend_the_goalkeeper(*later: DraftEntry) -> None:
    """Attribute events after a foul at 100 s that costs the only goalkeeper 30 s of play.

    The profile does not list the foul as an exclusion; only the snapshot gives it a duration.
    """
    assert wp.PENALTY_COMMITTED not in WaterPoloProfile().goalkeeper_exclusion_event_ids
    attribute(
        [entry(wp.PENALTY_COMMITTED, 100.0, player=home(1)), *later],
        presences=in_water(*STARTING_SEVEN),
        studio_snapshot=with_penalty_duration(studio_snapshot(), 30, wp.PENALTY_COMMITTED),
    )


@pytest.mark.parametrize("after_sec", [5.0, 25.0], ids=["within look-back", "past look-back"])
@pytest.mark.parametrize("definition_id", [wp.SAVE, wp.GOAL_CONCEDED])
def test_a_goalkeeper_out_by_any_timed_foul_is_not_confirmed(
    definition_id: UUID, after_sec: float
) -> None:
    event = entry(definition_id, 100.0 + after_sec)

    suspend_the_goalkeeper(event)

    assert event.event.match_lineup_id is None
    assert event.event.needs_review
    assert event.event.review_reasons == ["GOALKEEPER_RECENTLY_EXCLUDED"]
    assert candidate_ids(event) == [home(1)]
    assert event.event.candidate_lineup_ids[0].score == pytest.approx(GOALKEEPER_CANDIDATE_SCORE)


def test_a_goalkeeper_is_confirmed_again_after_the_time_of_the_foul() -> None:
    save = entry(wp.SAVE, 135.0)

    suspend_the_goalkeeper(save)

    assert save.event.match_lineup_id == home(1)
    assert not save.event.needs_review
    assert save.event.review_reasons == []


@pytest.mark.parametrize(("after_sec", "is_confirmed"), [(5.0, False), (25.0, True)])
def test_a_goalkeeper_who_may_return_early_from_a_timed_foul_is_only_doubted_for_the_look_back(
    after_sec: float, is_confirmed: bool
) -> None:
    save = entry(wp.SAVE, 100.0 + after_sec)

    # The steal ends the exclusion, but nobody saw who stands in the goal right after it.
    suspend_the_goalkeeper(entry(wp.STEAL, 102.0, cap=5), save)

    assert save.event.match_lineup_id == (home(1) if is_confirmed else None)
    assert save.event.review_reasons == ([] if is_confirmed else ["GOALKEEPER_RECENTLY_EXCLUDED"])


def test_a_disqualified_goalkeeper_leaves_the_goal_to_the_other_one() -> None:
    save = entry(wp.SAVE, 300.0)

    attribute([entry(wp.RED_CARD, 95.0, player=home(1)), save])

    assert save.event.match_lineup_id == home(13)
    assert not save.event.needs_review


def test_the_cap_tells_which_goalkeeper_made_a_mistake() -> None:
    mistake = entry(wp.GOALKEEPER_ERROR, 100.0, cap=13)
    mistake.evidence.raw_response = gemini_reply(13, 0.95, "red")

    attribute([mistake])

    assert mistake.event.match_lineup_id == home(13)


# --------------------------------------------------------------------- timeouts


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        pytest.param({"presences": in_water(*STARTING_SEVEN)}, 1, id="goalkeeper in the water"),
        pytest.param(
            {"goalkeepers_by_period": {"1": goalkeepers(13)}}, 13, id="goalkeeper of the period"
        ),
        pytest.param(
            {
                "presences": in_water(13, 2, 3, 4, 5, 6, 7),
                "goalkeepers_by_period": {"1": goalkeepers(1)},
            },
            13,
            id="goalkeeper of the period on the bench",
        ),
        pytest.param(
            {"presences": in_water(2, 3, 4, 5, 6, 7), "home_captain_lineup_id": home(5)},
            5,
            id="captain",
        ),
        pytest.param(
            {"presences": in_water(3, 4, 5, 6, 7, 8), "home_captain_lineup_id": home(2)},
            3,
            id="captain on the bench",
        ),
        pytest.param({"presences": in_water(7, 4, 6, 8)}, 4, id="lowest number"),
        pytest.param({}, 1, id="no presences"),
        pytest.param({"presences": in_water(5, until=50.0)}, 1, id="nobody in the water"),
    ],
)
def test_a_timeout_goes_to_a_player_of_the_team(values: dict[str, Any], expected: int) -> None:
    timeout = entry(wp.TIMEOUT, 100.0, source="protocol")

    attribute([timeout], **values)

    assert timeout.event.match_lineup_id == home(expected)
    # The player stands for the team, so nothing is claimed about a cap.
    assert timeout.event.resolved_cap_number is None
    assert not timeout.event.needs_review


def test_a_timeout_never_goes_to_an_excluded_or_disqualified_player() -> None:
    timeout = entry(wp.TIMEOUT, 100.0, source="protocol")
    fouls = [
        entry(wp.RED_CARD, 20.0, player=home(1)),
        entry(wp.EXCLUSION, 95.0, player=home(5)),
    ]

    attribute(
        [*fouls, timeout],
        presences=in_water(1, 5, 6, 7, 8),
        home_captain_lineup_id=home(5),
    )

    assert timeout.event.match_lineup_id == home(6)


def test_a_timeout_goes_to_the_bench_before_it_goes_to_an_excluded_player() -> None:
    timeout = entry(wp.TIMEOUT, 100.0, source="protocol")
    exclusion = entry(wp.EXCLUSION, 95.0, player=home(1))

    # Nobody else is known to be in the water.
    attribute([exclusion, timeout], presences=in_water(1))

    assert timeout.event.match_lineup_id == home(2)


def test_a_timeout_of_the_guests_goes_to_a_guest() -> None:
    timeout = entry(wp.TIMEOUT, 100.0, GUEST, source="protocol")

    attribute([timeout], guest_captain_lineup_id=guest(9), presences=in_water(9, 3, side_digit=2))

    assert timeout.event.match_lineup_id == guest(9)
