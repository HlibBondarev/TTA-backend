"""SportProfile resolution, goalkeeper logic, and deterministic internal promptCode generation."""

from __future__ import annotations

import random
from uuid import uuid4

import pytest

from tests.support import load_sample_snapshot, make_context, with_penalty_duration
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.lineup_matcher import LineupMatcher
from video_analyzer.schemas.draft import CandidateLineup, FoulImpact
from video_analyzer.schemas.request import EventDefinitionSnapshot, LineupEntry
from video_analyzer.sport import (
    DefaultProfile,
    PositionId,
    SportId,
    SportProfile,
    UnsupportedSnapshotError,
    WaterPoloProfile,
    build_event_catalog,
    resolve_sport_profile,
)
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import resolve_exclusion_duration_sec


def _definition(name: str, short: str, positive: bool = True) -> EventDefinitionSnapshot:
    return EventDefinitionSnapshot(id=uuid4(), name=name, short_name=short, is_positive=positive)


def test_resolves_the_water_polo_profile_from_the_system_sport_id() -> None:
    profile = resolve_sport_profile(wp.SPORT_ID)

    assert isinstance(profile, WaterPoloProfile)
    assert profile.key == "water_polo"
    assert profile.sport_id == wp.SPORT_ID


def test_unknown_sport_id_fails_fast_with_a_clear_error() -> None:
    unknown = SportId(uuid4())

    with pytest.raises(UnsupportedSnapshotError, match=str(unknown)):
        resolve_sport_profile(unknown)


def test_default_profile_is_sport_neutral() -> None:
    profile = DefaultProfile()

    assert profile.key == "default"
    assert profile.sport_id is None
    assert profile.goalkeeper_label_token is None
    assert profile.is_goalkeeper(wp.GOALKEEPER_POSITION_ID) is False
    assert "water" not in profile.pass1_text.active_players_label.lower()
    assert "swim" not in profile.pass1_text.period_start_cue.lower()


def test_water_polo_profile_detects_the_goalkeeper_by_position_id() -> None:
    profile = WaterPoloProfile()
    lineup = load_sample_snapshot().lineup
    goalkeepers = {entry.number for entry in lineup if profile.is_goalkeeper(entry.position_id)}

    assert goalkeepers == {
        entry.number for entry in lineup if entry.position_id == wp.GOALKEEPER_POSITION_ID
    }
    assert goalkeepers
    assert not profile.is_goalkeeper(PositionId(uuid4()))
    assert profile.goalkeeper_label_token == "goalkeeper"


def test_goalkeeper_detection_ignores_position_names() -> None:
    profile = WaterPoloProfile()
    renamed = LineupEntry(
        id=uuid4(),
        player_roster_id=uuid4(),
        first_name="A",
        last_name="B",
        number=1,
        position_id=PositionId(uuid4()),
        position_name="Goalkeeper",
        position_short_name="GK",
    )

    assert not profile.is_goalkeeper(renamed.position_id)


def test_water_polo_profile_identifies_goalkeeper_events() -> None:
    catalog = make_context().event_catalog
    by_name = {d.name: d.event_definition_id for d in catalog if d.is_positive or d.name != "Goal"}
    profile = WaterPoloProfile()
    assert profile.is_goalkeeper_event(by_name["Save"])
    assert profile.is_goalkeeper_event(by_name["Goalkeeper Error"])
    assert not profile.is_goalkeeper_event(by_name["Steal"])
    assert not DefaultProfile().is_goalkeeper_event(by_name["Save"])


def _unresolved_fallback(name: str, profile: SportProfile) -> list[CandidateLineup]:
    snapshot = load_sample_snapshot()
    definition = next(d for d in make_context(snapshot).event_catalog if d.name == name)
    candidate = Pass1EventCandidate(
        video_time_sec=1.0,
        definition=definition,
        period_number=1,
        actor_bbox_normalized=None,
        pool_zone_hint=None,
        cap_color_hint=None,
        confidence=0.9,
    )
    outcome = LineupMatcher().resolve(candidate, None, make_context(snapshot, profile=profile), 0.8)
    return outcome.candidate_lineup_ids


@pytest.mark.parametrize(("seconds", "expected"), [(15, 15.0), (22, 22.0), (None, 18.0)])
def test_the_snapshot_tells_how_long_an_exclusion_lasts(
    seconds: int | None, expected: float
) -> None:
    context = make_context(with_penalty_duration(load_sample_snapshot(), seconds))

    duration = resolve_exclusion_duration_sec(context.profile, context.event_catalog)

    assert duration == pytest.approx(expected)


@pytest.mark.parametrize(("seconds", "expected"), [(15, 15.0), (None, 18.0)])
def test_a_red_card_does_not_change_the_duration_of_an_exclusion(
    seconds: int | None, expected: float
) -> None:
    snapshot = with_penalty_duration(load_sample_snapshot(), seconds)
    context = make_context(with_penalty_duration(snapshot, 240, wp.RED_CARD))

    duration = resolve_exclusion_duration_sec(context.profile, context.event_catalog)

    assert duration == pytest.approx(expected)


@pytest.mark.parametrize("seconds", [18, None], ids=["snapshot", "default"])
def test_a_red_card_without_a_foul_impact_is_still_no_exclusion(seconds: int | None) -> None:
    snapshot = with_penalty_duration(load_sample_snapshot(), seconds)
    snapshot = with_penalty_duration(snapshot, 240, wp.RED_CARD)
    definitions = [
        item.model_copy(update={"foul_impact": FoulImpact.NONE}) if item.id == wp.RED_CARD else item
        for item in snapshot.event_definitions
    ]
    context = make_context(snapshot.model_copy(update={"event_definitions": definitions}))

    duration = resolve_exclusion_duration_sec(context.profile, context.event_catalog)

    assert context.profile.disqualifying_event_ids == {wp.RED_CARD}
    assert duration == pytest.approx(18.0)


def test_a_sport_without_exclusions_has_no_exclusion_duration() -> None:
    catalog = make_context().event_catalog

    assert resolve_exclusion_duration_sec(DefaultProfile(), catalog) == pytest.approx(0.0)


def test_goalkeeper_fallback_ranking_depends_on_the_profile() -> None:
    goalkeeper_error = _unresolved_fallback("Goalkeeper Error", WaterPoloProfile())
    neutral = _unresolved_fallback("Save", DefaultProfile())

    # Goalkeeper Error keeps the role heuristic and lists the goalkeepers only (#210).
    assert [c.cap_number for c in goalkeeper_error] == [1, 13]
    assert {c.reason for c in goalkeeper_error} == {"Goalkeeper role heuristic"}
    assert {c.reason for c in neutral} == {"Team lineup candidate"}


def test_strict_goalkeeper_fallback_lists_goalkeepers_only() -> None:
    candidates = _unresolved_fallback("Save", WaterPoloProfile())

    # No field player and no fixed 0.45 heuristic score for a save (#180).
    assert [c.cap_number for c in candidates] == [1, 13]
    assert {c.reason for c in candidates} == {"Goalkeeper in lineup"}


def test_prompt_codes_are_unique_deterministic_and_bijective_with_ids() -> None:
    definitions = load_sample_snapshot().event_definitions
    first = build_event_catalog(definitions)
    second = build_event_catalog(definitions)

    assert [d.prompt_code for d in first] == [d.prompt_code for d in second]
    codes = [d.prompt_code for d in first]
    assert len(codes) == len(set(codes)) == 26
    assert {d.event_definition_id for d in first} == {d.id for d in definitions}
    assert [d.event_definition_id for d in first] == [d.id for d in definitions]
    assert all(c.startswith("EVT_") and c.endswith(("_POS", "_NEG")) for c in codes)


def test_prompt_codes_do_not_depend_on_input_order() -> None:
    definitions = list(load_sample_snapshot().event_definitions)
    shuffled = definitions[:]
    random.Random(7).shuffle(shuffled)

    expected = {d.event_definition_id: d.prompt_code for d in build_event_catalog(definitions)}
    actual = {d.event_definition_id: d.prompt_code for d in build_event_catalog(shuffled)}
    assert actual == expected


def test_duplicate_names_get_distinct_codes_with_polarity_suffix() -> None:
    catalog = build_event_catalog([_definition("Goal", "G", True), _definition("Goal", "G", False)])
    positive, negative = catalog
    assert positive.prompt_code.endswith("_G_POS")
    assert negative.prompt_code.endswith("_G_NEG")
    assert positive.prompt_code != negative.prompt_code


def test_prompt_code_sanitizes_short_names_with_a_fallback() -> None:
    catalog = build_event_catalog(
        [_definition("A", "red card (18s)"), _definition("B", "  ---  "), _definition("C", "")]
    )
    codes = [d.prompt_code for d in catalog]
    assert codes[0] == "EVT_01_REDCARD18S_POS"
    assert codes[1] == "EVT_02_X_POS"
    assert codes[2] == "EVT_03_X_POS"
