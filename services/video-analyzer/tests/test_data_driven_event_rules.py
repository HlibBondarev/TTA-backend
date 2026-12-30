"""Event rules that come from the match snapshot, whatever the sport is (#288).

The first part plays a made-up sport: its events, pairs and goalkeepers are only known from the
snapshot, so nothing here may depend on the ids of water polo.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.protocol_support import lineup_id, studio_payload
from tests.studio_analysis_support import studio_project
from tests.support import load_sample_snapshot, make_context
from tests.test_orchestrator_and_api import _orchestrator_with
from tests.test_studio_attribution import COLORS, attribute, entry
from tests.test_verification_pipeline import _raw_event, _SingleChunkPass1
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.models import Pass1ChunkResult
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.pass2.goalkeeper_attribution import goalkeeper_entries
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.schemas.request import (
    AnalyzeJobRequest,
    EventDefinitionPairSnapshot,
    LineupEntry,
)
from video_analyzer.sport import DefaultProfile, WaterPoloProfile, profile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import build_event_catalog
from video_analyzer.sport.ids import EventDefinitionId, PositionId, SportId
from video_analyzer.studio.draft_entry import DraftEntry, index_catalog
from video_analyzer.studio.draft_models import StudioDraftEvent
from video_analyzer.studio.physical_actions import ACTION_RULES
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import GUEST, HOME, TeamSide
from video_analyzer.studio.spatial_coords import (
    NO_PLACE,
    EventPlace,
    EventPlacer,
    share_places_by_proximity,
)
from video_analyzer.studio.team_context import team_context

SPORT_ID = SportId(UUID("5a000000-0000-4000-8000-000000000001"))
POSITION_ID = "5b000000-0000-4000-8000-000000000001"
SUSPENSION_SEC = 40


def _event_id(number: int) -> EventDefinitionId:
    return EventDefinitionId(UUID(f"5c000000-0000-4000-8000-{number:012d}"))


SCORE, CONCEDED, OWN_GOAL = _event_id(1), _event_id(2), _event_id(3)
THROW, STOP = _event_id(4), _event_id(5)
INTERCEPTION, LOST_BALL = _event_id(6), _event_id(7)
SUSPENSION, EXPULSION = _event_id(8), _event_id(9)
PASS = _event_id(10)


def _definition(event_id: EventDefinitionId, name: str, **values: Any) -> dict[str, Any]:
    defaults = {
        "id": str(event_id),
        "name": name,
        "shortName": name[:5],
        "isPositive": True,
        "isShot": False,
        "score": 0,
        "foulImpact": 0,
        "penaltyDurationSeconds": None,
        "isTeamEvent": False,
        "possessionChange": "None",
        "isOwnGoal": False,
    }
    return defaults | values


DEFINITIONS = [
    _definition(SCORE, "Score", isShot=True, score=2),
    _definition(CONCEDED, "Conceded", isPositive=False, isShot=True, score=2),
    _definition(OWN_GOAL, "Own Score", isPositive=False, score=2, isOwnGoal=True),
    _definition(THROW, "Throw", isShot=True),
    _definition(STOP, "Stop", isShot=True),
    _definition(INTERCEPTION, "Interception", possessionChange="Gained"),
    _definition(LOST_BALL, "Lost Ball", isPositive=False, possessionChange="Lost"),
    _definition(SUSPENSION, "Suspension", isPositive=False, penaltyDurationSeconds=SUSPENSION_SEC),
    _definition(
        EXPULSION,
        "Expulsion",
        isPositive=False,
        foulImpact=2,
        penaltyDurationSeconds=SUSPENSION_SEC,
    ),
    _definition(PASS, "Pass"),
]


def _pair(first: EventDefinitionId, second: EventDefinitionId, **flags: bool) -> dict[str, Any]:
    return {"firstEventDefinitionId": str(first), "secondEventDefinitionId": str(second)} | flags


PAIRS = [
    _pair(THROW, STOP, syncFieldMirrored=True, syncShotLocation=True),
    _pair(SCORE, CONCEDED, syncShotLocation=True),
    _pair(INTERCEPTION, LOST_BALL, syncFieldMirrored=True, inferByProximity=True),
]
PAIR_MODELS = [EventDefinitionPairSnapshot.model_validate(pair) for pair in PAIRS]


class _MadeUpProfile(DefaultProfile):
    """A sport that knows which events exist and which one a goalkeeper performs, but no more."""

    @property
    def key(self) -> str:
        return "made_up"

    @property
    def system_event_definition_ids(self) -> frozenset[EventDefinitionId]:
        return frozenset(_event_id(number) for number in range(1, 11))

    @property
    def goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        return frozenset({STOP})

    @property
    def strict_goalkeeper_event_ids(self) -> frozenset[EventDefinitionId]:
        return frozenset({STOP})


@pytest.fixture
def match(monkeypatch: pytest.MonkeyPatch) -> StudioProject:
    """A match of the made-up sport; the player with cap 7 is the goalkeeper of each team."""
    monkeypatch.setitem(profile._PROFILE_FACTORIES, SPORT_ID, _MadeUpProfile)  # noqa: SLF001
    payload = studio_payload(eventDefinitions=DEFINITIONS, eventDefinitionPairs=PAIRS)
    payload["sport"] = {"id": str(SPORT_ID), "name": "Made up", "shortName": "MU"}
    for player in (*payload["homeLineup"], *payload["guestLineup"]):
        player |= {"positionId": POSITION_ID, "isGoalkeeper": player["number"] == 7}
    return studio_project(studio_snapshot=payload)


def _entry(
    project: StudioProject,
    event_id: EventDefinitionId,
    time_sec: float,
    side: TeamSide = HOME,
    **values: Any,
) -> DraftEntry:
    catalog = index_catalog(build_event_catalog(project.studio_snapshot.event_definitions))
    return entry(event_id, time_sec, side, catalog=catalog, **values)


# --------------------------------------------------------------------- places


def test_the_pairs_of_the_snapshot_tell_which_places_are_shared(match: StudioProject) -> None:
    placer = EventPlacer(40.0, match.studio_snapshot.event_definition_pairs)
    place = EventPlace((85.0, 30.0), (50.0, 20.0))

    # The order of a pair does not tell which team acted.
    assert placer.reacting(THROW, STOP, place) == EventPlace((15.0, 70.0), (50.0, 20.0))
    assert placer.reacting(STOP, THROW, place) == EventPlace((15.0, 70.0), (50.0, 20.0))
    assert placer.reacting(SCORE, CONCEDED, place) == EventPlace(None, (50.0, 20.0))
    assert placer.reacting(INTERCEPTION, LOST_BALL, place) == EventPlace((15.0, 70.0), None)
    assert placer.reacting(SCORE, STOP, place) == NO_PLACE


@pytest.mark.parametrize("side", [HOME, GUEST])
def test_the_view_of_one_team_keeps_the_pairs_of_the_match(
    match: StudioProject, side: TeamSide
) -> None:
    context = team_context(match.studio_snapshot, side, COLORS)

    assert context.snapshot.event_definition_pairs == PAIR_MODELS


def _draft_event(
    event_id: EventDefinitionId,
    time_sec: float | None,
    side: TeamSide,
    location: tuple[float, float] | None = None,
    **values: Any,
) -> StudioDraftEvent:
    x, y = location or (None, None)
    fields: dict[str, Any] = {
        "id": uuid4(),
        "event_definition_id": event_id,
        "prompt_code": "EVT",
        "event_name": "Event",
        "is_positive": True,
        "is_shot": False,
        "period_number": 1,
        "video_time_sec": time_sec,
        "event_timestamp": datetime(2026, 12, 5, 10, 0, tzinfo=UTC),
        "event_confidence": 0.9,
        "team_side": side,
        "team_id": uuid4(),
        "cap_color": "white",
        "source": "visual",
        "location_x": x,
        "location_y": y,
    }
    return StudioDraftEvent(**(fields | values))


def _place(event: StudioDraftEvent) -> tuple[float | None, float | None]:
    return event.location_x, event.location_y


@pytest.mark.parametrize("is_reversed", [False, True])
def test_two_reports_of_one_moment_share_their_place(is_reversed: bool) -> None:
    known = _draft_event(INTERCEPTION, 100.0, HOME, (40.0, 20.0))
    unknown = _draft_event(LOST_BALL, 102.0, GUEST)

    share_places_by_proximity([unknown, known] if is_reversed else [known, unknown], PAIR_MODELS)

    assert _place(known) == (40.0, 20.0)
    assert _place(unknown) == (60.0, 80.0)


@pytest.mark.parametrize(
    ("event_id", "time_sec", "side", "values"),
    [
        pytest.param(LOST_BALL, 102.1, GUEST, {}, id="too late"),
        pytest.param(LOST_BALL, None, GUEST, {}, id="no time"),
        pytest.param(LOST_BALL, 100.0, HOME, {}, id="same team"),
        pytest.param(LOST_BALL, 100.0, GUEST, {"period_number": 2}, id="other period"),
        pytest.param(LOST_BALL, 100.0, GUEST, {"mirrored_event_id": uuid4()}, id="linked"),
        pytest.param(PASS, 100.0, GUEST, {}, id="no pair"),
        pytest.param(THROW, 100.0, GUEST, {}, id="pair of other events"),
    ],
)
def test_other_events_do_not_share_their_place(
    event_id: EventDefinitionId, time_sec: float | None, side: TeamSide, values: dict[str, Any]
) -> None:
    known = _draft_event(INTERCEPTION, 100.0, HOME, (40.0, 20.0))
    other = _draft_event(event_id, time_sec, side, **values)

    share_places_by_proximity([known, other], PAIR_MODELS)

    assert _place(other) == (None, None)


def test_a_linked_partner_is_not_a_partner_for_others() -> None:
    linked = _draft_event(INTERCEPTION, 100.0, HOME, mirrored_event_id=uuid4())
    free = _draft_event(INTERCEPTION, 101.0, HOME, (40.0, 20.0))
    lost = _draft_event(LOST_BALL, 100.1, GUEST)

    share_places_by_proximity([linked, free, lost], PAIR_MODELS)

    assert _place(lost) == (60.0, 80.0)
    assert _place(linked) == (None, None)


def test_every_event_belongs_to_at_most_one_other() -> None:
    known = _draft_event(INTERCEPTION, 100.0, HOME, (40.0, 20.0))
    # Both are equally close; only the first one is the partner.
    lost = [_draft_event(LOST_BALL, time_sec, GUEST) for time_sec in (99.0, 101.0)]

    share_places_by_proximity([lost[0], known, lost[1]], PAIR_MODELS)

    assert [_place(event) for event in lost] == [(60.0, 80.0), (None, None)]


def test_an_event_of_several_pairs_belongs_to_the_closest_partner() -> None:
    pairs = [
        *PAIR_MODELS,
        EventDefinitionPairSnapshot.model_validate(
            _pair(LOST_BALL, PASS, syncFieldMirrored=True, inferByProximity=True)
        ),
    ]
    interception = _draft_event(INTERCEPTION, 100.0, HOME, (40.0, 20.0))
    closer = _draft_event(PASS, 101.0, HOME, (10.0, 10.0))
    lost = _draft_event(LOST_BALL, 101.2, GUEST)

    share_places_by_proximity([interception, closer, lost], pairs)

    assert _place(lost) == (90.0, 90.0)


# --------------------------------------------------------------------- players on the field


def _is_back(project: StudioProject, *between: DraftEntry, foul: DraftEntry) -> bool:
    """Tell whether the player with cap 4 can act soon after a foul at 10 s."""
    probe = _entry(project, PASS, 20.0, cap=4)
    attribute([foul, *between, probe], project)
    return probe.event.match_lineup_id == lineup_id(1, 4)


def test_a_timed_foul_removes_the_player_for_the_time_of_the_snapshot(
    match: StudioProject,
) -> None:
    during = _entry(match, PASS, 10.0 + SUSPENSION_SEC - 0.1, cap=4)
    after = _entry(match, PASS, 10.0 + SUSPENSION_SEC, cap=4)

    attribute([_entry(match, SUSPENSION, 10.0, player=lineup_id(1, 4)), during, after], match)

    assert during.event.match_lineup_id is None
    assert after.event.match_lineup_id == lineup_id(1, 4)


def test_a_disqualifying_foul_with_a_time_removes_the_player_for_good(
    match: StudioProject,
) -> None:
    after = _entry(match, PASS, 10.0 + 2 * SUSPENSION_SEC, cap=4)

    attribute([_entry(match, EXPULSION, 10.0, player=lineup_id(1, 4)), after], match)

    assert after.event.match_lineup_id is None


@pytest.mark.parametrize(
    ("event_id", "side", "expected"),
    [
        pytest.param(INTERCEPTION, HOME, True, id="own team gained the ball"),
        pytest.param(INTERCEPTION, GUEST, False, id="other team gained the ball"),
        pytest.param(LOST_BALL, GUEST, True, id="other team lost the ball"),
        pytest.param(LOST_BALL, HOME, False, id="own team lost the ball"),
        pytest.param(SCORE, GUEST, True, id="other team scored"),
        pytest.param(SCORE, HOME, False, id="own team scored"),
        pytest.param(CONCEDED, HOME, True, id="own team conceded"),
        pytest.param(CONCEDED, GUEST, False, id="other team conceded"),
        pytest.param(OWN_GOAL, HOME, True, id="own goal of the own team"),
        pytest.param(OWN_GOAL, GUEST, False, id="own goal of the other team"),
        pytest.param(THROW, GUEST, False, id="saved throw"),
    ],
)
def test_the_snapshot_tells_what_ends_an_exclusion(
    match: StudioProject, event_id: EventDefinitionId, side: TeamSide, expected: bool
) -> None:
    foul = _entry(match, SUSPENSION, 10.0, player=lineup_id(1, 4))

    assert _is_back(match, _entry(match, event_id, 15.0, side), foul=foul) is expected


# --------------------------------------------------------------------- goalkeepers


def test_the_flag_of_the_snapshot_tells_who_is_the_goalkeeper(match: StudioProject) -> None:
    stop = _entry(match, STOP, 100.0)

    attribute([stop], match)

    assert stop.event.match_lineup_id == lineup_id(1, 7)


def test_goalkeeper_events_are_read_from_the_flagged_players(match: StudioProject) -> None:
    lineup = match.studio_snapshot.home_lineup

    assert role_allowed_caps(lineup, STOP, _MadeUpProfile()) == [7]
    assert 7 not in role_allowed_caps(lineup, PASS, _MadeUpProfile())


def _player(position_id: UUID, is_goalkeeper: bool | None) -> LineupEntry:
    values = {"position_id": PositionId(position_id), "is_goalkeeper": is_goalkeeper}
    return load_sample_snapshot().lineup[1].model_copy(update=values)


@pytest.mark.parametrize(
    ("position_id", "is_goalkeeper", "expected"),
    [
        pytest.param(wp.GOALKEEPER_POSITION_ID, True, True, id="both agree"),
        pytest.param(wp.GOALKEEPER_POSITION_ID, False, False, id="the database says no"),
        pytest.param(UUID(POSITION_ID), True, True, id="the database says yes"),
        pytest.param(wp.GOALKEEPER_POSITION_ID, None, True, id="old snapshot, goalkeeper"),
        pytest.param(UUID(POSITION_ID), None, False, id="old snapshot, field player"),
    ],
)
def test_the_database_decides_before_the_profile_does(
    position_id: UUID, is_goalkeeper: bool | None, expected: bool
) -> None:
    player = _player(position_id, is_goalkeeper)

    assert WaterPoloProfile().is_goalkeeper_entry(player) is expected
    assert goalkeeper_entries([player], WaterPoloProfile()) == ([player] if expected else [])


# --------------------------------------------------------------------- weak shot on goal


def test_the_model_is_never_offered_a_weak_shot(tmp_path: Path) -> None:
    context = make_context()
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")

    prompt = Pass1PromptBuilder().build_chunk_prompt(context, chunk)

    offered = {definition.event_definition_id for definition in context.detectable_events}
    assert offered == wp.SYSTEM_EVENT_DEFINITION_IDS - {wp.WEAK_SHOT_ON_GOAL}
    for definition in context.event_catalog:
        assert (definition.prompt_code in prompt) == (definition.event_definition_id in offered)


def test_a_saved_shot_is_a_shot_on_goal_until_a_reviewer_says_more() -> None:
    water_polo = WaterPoloProfile()
    events: Sequence[EventDefinitionId] = sorted(wp.SYSTEM_EVENT_DEFINITION_IDS)

    assert not any(water_polo.can_relabel(event_id, wp.WEAK_SHOT_ON_GOAL) for event_id in events)
    assert str(wp.WEAK_SHOT_ON_GOAL) not in repr(ACTION_RULES)
    assert str(wp.SHOT_ON_GOAL) in repr(ACTION_RULES)


def test_a_made_up_weak_shot_never_reaches_the_draft(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    codes = {d.event_definition_id: d.prompt_code for d in make_context().event_catalog}
    weak, shot = codes[wp.WEAK_SHOT_ON_GOAL], codes[wp.SHOT_ON_GOAL]
    pass1 = _SingleChunkPass1(
        Pass1ChunkResult(period_events=[_raw_event(weak, 20.0), _raw_event(shot, 40.0)])
    )

    draft = _orchestrator_with(tmp_path, pass1=pass1).run(sample_job_request)

    assert [event.event_definition_id for event in draft.events] == [wp.SHOT_ON_GOAL]
    assert any(weak in warning for warning in draft.diagnostics.warnings)
