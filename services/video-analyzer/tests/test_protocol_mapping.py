"""Cap color resolution, lineup attribution, event mapping and lenient reading of raw rows."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from tests.protocol_support import (
    GUEST_TEAM,
    HOME_TEAM,
    image_base64,
    lineup_id,
    sheet_payload,
    studio_payload,
    studio_snapshot,
    validate_sheet,
)
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.studio.protocol_cap_colors import normalize_name
from video_analyzer.studio.protocol_models import (
    ACTION_EVENT_DEFINITION_IDS,
    ProtocolActionCode,
    ProtocolParseRequest,
    ProtocolRosterEntry,
    RawProtocolEvent,
)

CLOCK_PERIOD_ROW = {"period_number": 1, "clock": "5:00"}


def _swap_colors(sheet: dict[str, Any]) -> dict[str, Any]:
    """The same match with the home team in blue: only the names change sides."""
    header, rosters = sheet["header"], sheet["rosters"]
    header["white_team_name"], header["blue_team_name"] = (
        header["blue_team_name"],
        header["white_team_name"],
    )
    pairs = zip(rosters["white"]["players"], rosters["blue"]["players"], strict=True)
    for white, blue in pairs:
        white["player_name"], blue["player_name"] = blue["player_name"], white["player_name"]
    return sheet


def _without_team_names(sheet: dict[str, Any]) -> dict[str, Any]:
    sheet["header"] |= {"white_team_name": None, "blue_team_name": None}
    return sheet


def _without_player_names(sheet: dict[str, Any]) -> dict[str, Any]:
    for color in ("white", "blue"):
        for row in sheet["rosters"][color]["players"]:
            row["player_name"] = None
    return sheet


# --------------------------------------------------------------------- cap colors


@pytest.mark.parametrize(("hint", "guest"), [("white", "blue"), ("blue", "white")])
def test_hint_wins_over_the_names_on_the_sheet(hint: str, guest: str) -> None:
    mapping = validate_sheet(sheet_payload(), hint=hint).cap_color_mapping

    assert (mapping.home_cap_color, mapping.guest_cap_color) == (hint, guest)
    assert (mapping.source, mapping.confidence) == ("hint", 1.0)


@pytest.mark.parametrize(("swapped", "home_color"), [(False, "white"), (True, "blue")])
def test_team_names_identify_the_colors(swapped: bool, home_color: str) -> None:
    sheet = _swap_colors(sheet_payload()) if swapped else sheet_payload()

    mapping = validate_sheet(sheet).cap_color_mapping

    assert (mapping.source, mapping.home_cap_color) == ("team_name_match", home_color)
    assert mapping.confidence == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("home", "guest"),
    [
        # TTA may store Latin names, other quotes or a longer official name.
        ("Dynamo Lviv", "Kharkiv Politekhnik"),
        ("ВПК «ДИНАМО» (Львів)", "Харків-Політехнік"),
    ],
)
def test_team_names_match_across_alphabets_and_punctuation(home: str, guest: str) -> None:
    teams = studio_payload()["teams"]
    teams["home"]["name"], teams["guest"]["name"] = guest, home

    mapping = validate_sheet(sheet_payload(), studio_snapshot(teams=teams)).cap_color_mapping

    assert (mapping.source, mapping.home_cap_color) == ("team_name_match", "blue")


def test_one_readable_team_name_is_enough() -> None:
    sheet = sheet_payload()
    sheet["header"] |= {"white_team_name": GUEST_TEAM, "blue_team_name": None}

    mapping = validate_sheet(sheet).cap_color_mapping

    assert (mapping.source, mapping.home_cap_color) == ("team_name_match", "blue")


@pytest.mark.parametrize("ambiguous", [None, "Динамо", "Збірна"])
def test_rosters_decide_when_the_team_names_do_not(ambiguous: str | None) -> None:
    teams = studio_payload()["teams"]
    teams["home"]["name"], teams["guest"]["name"] = "Динамо Львів", "Динамо Київ"
    sheet = _swap_colors(sheet_payload())
    sheet["header"] |= {"white_team_name": ambiguous, "blue_team_name": ambiguous}

    mapping = validate_sheet(sheet, studio_snapshot(teams=teams)).cap_color_mapping

    assert (mapping.source, mapping.home_cap_color) == ("roster_name_match", "blue")
    # Not exactly 1: two surnames of the opposing teams look alike under the same cap number.
    assert mapping.confidence > 0.9


def test_rosters_identify_the_colors_from_a_single_known_lineup() -> None:
    sheet = _without_team_names(_swap_colors(sheet_payload()))

    mapping = validate_sheet(sheet, studio_snapshot(guestLineup=[])).cap_color_mapping

    assert (mapping.source, mapping.home_cap_color) == ("roster_name_match", "blue")


def test_too_few_matching_players_are_not_evidence() -> None:
    sheet = _without_team_names(sheet_payload())
    for color in ("white", "blue"):
        sheet["rosters"][color]["players"] = sheet["rosters"][color]["players"][:1]

    assert validate_sheet(sheet).cap_color_mapping.source == "default_home_white"


def _sheet_with_white_roster(rows: list[tuple[int, str]]) -> dict[str, Any]:
    """A sheet without team names whose only roster rows are these white caps and names."""
    sheet = _without_team_names(sheet_payload(()))
    sheet["rosters"]["blue"]["players"] = []
    sheet["rosters"]["white"]["players"] = [
        {"cap_number": cap, "player_name": name} for cap, name in rows
    ]
    return sheet


@pytest.mark.parametrize(
    ("rows", "source"),
    [
        ([(1, "Захарчук"), (2, "Дмитрук"), (3, "Федоров")], "roster_name_match"),
        # The same row read three times is one player, not three.
        ([(1, "Захарчук")] * 3, "default_home_white"),
        ([(1, "Захарчук"), (2, "Дмитрук"), (2, "Дмитрук")], "default_home_white"),
        # A repeated row still counts once, but contradicting rows of one cap do not count.
        ([(1, "Захарчук"), (2, "Дмитрук"), (3, "Федоров")] * 2, "roster_name_match"),
        (
            [(1, "Захарчук"), (2, "Дмитрук"), (3, "Федоров"), (3, "Коваленко")],
            "default_home_white",
        ),
        (
            [(1, "Захарчук"), (2, "Дмитрук"), (3, "Коваленко"), (3, "Федоров")],
            "default_home_white",
        ),
    ],
)
def test_only_distinct_consistent_caps_are_roster_evidence(
    rows: list[tuple[int, str]], source: str
) -> None:
    mapping = validate_sheet(_sheet_with_white_roster(rows)).cap_color_mapping

    assert mapping.source == source
    assert mapping.home_cap_color == ("blue" if source == "roster_name_match" else "white")


def test_unknown_teams_default_to_home_white_and_mark_every_attributed_row() -> None:
    sheet = _without_player_names(_without_team_names(sheet_payload()))
    sheet["events"][0]["cap_color"] = None

    result = validate_sheet(sheet)

    issue = next(i for i in result.report.issues if i.code == "CAP_COLOR_MAPPING_UNCERTAIN")
    assert issue.severity == "warning"
    # A row without a color has no team to confirm; it is reported for the missing color.
    assert issue.row_indexes == [event.row_index for event in result.events[1:]]
    assert "CAP_COLOR_MAPPING_UNCERTAIN" not in result.events[0].issue_codes
    assert all(event.needs_review for event in result.events)


def test_uncertain_mapping_alone_keeps_the_sheet_valid() -> None:
    result = validate_sheet(_without_player_names(_without_team_names(sheet_payload())))

    mapping = result.cap_color_mapping
    assert (mapping.home_cap_color, mapping.source) == ("white", "default_home_white")
    assert mapping.confidence == 0.0
    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("CAP_COLOR_MAPPING_UNCERTAIN", "warning")
    ]
    assert result.report.is_valid is True
    assert all(event.needs_review for event in result.events)


def test_normalize_name_transliterates_and_drops_punctuation() -> None:
    assert normalize_name("  «Динамо-Львів»  №2 ") == "dynamo lviv 2"
    assert normalize_name(None) == ""


# --------------------------------------------------------------------- lineup attribution


def test_events_resolve_to_the_lineup_of_the_mapped_team() -> None:
    events = validate_sheet(sheet_payload()).events

    assert (events[0].team_side, events[0].match_lineup_id) == ("home", lineup_id(1, 4))
    assert (events[2].team_side, events[2].match_lineup_id) == ("guest", lineup_id(2, 7))


def test_empty_opponent_lineup_is_one_warning_and_keeps_the_sheet_valid() -> None:
    result = validate_sheet(sheet_payload(), studio_snapshot(guestLineup=[]))

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("CAP_NOT_IN_LINEUP", "warning")
    ]
    guest_rows = [e for e in result.events if e.team_side == "guest" and not e.is_team_event]
    assert result.report.issues[0].row_indexes == [event.row_index for event in guest_rows]
    assert all(event.match_lineup_id is None for event in guest_rows)
    assert all(e.match_lineup_id for e in result.events if e.team_side == "home" and e.cap_number)
    assert result.report.is_valid is True


def test_cap_missing_from_a_filled_lineup_is_an_error() -> None:
    lineup = [entry for entry in studio_payload()["homeLineup"] if entry["number"] != 5]

    result = validate_sheet(sheet_payload(), studio_snapshot(homeLineup=lineup))

    assert {(i.code, i.severity) for i in result.report.issues} == {("CAP_NOT_IN_LINEUP", "error")}
    flagged = [e for e in result.events if e.needs_review]
    assert {(e.cap_color, e.cap_number) for e in flagged} == {("white", 5)}
    assert result.report.is_valid is False


def test_cap_worn_by_two_lineup_entries_is_never_guessed() -> None:
    lineup = studio_payload()["homeLineup"]
    lineup[0]["number"] = 5

    result = validate_sheet(sheet_payload(), studio_snapshot(homeLineup=lineup))

    goal = result.events[3]
    assert (goal.cap_number, goal.match_lineup_id) == (5, None)
    assert goal.issue_codes == ["CAP_NOT_IN_LINEUP"]


# --------------------------------------------------------------------- action codes


@pytest.mark.parametrize(
    ("code", "definition_id", "is_disqualification"),
    [
        ("Г", wp.GOAL, False),
        ("В", wp.EXCLUSION, False),
        ("ВЗ", wp.RED_CARD, True),
        ("БЗ", wp.RED_CARD, True),
        ("ЧК", wp.RED_CARD, True),
        ("П", wp.PENALTY_COMMITTED, False),
        ("ТА", wp.TIMEOUT, False),
        ("НР", wp.PENALTY_MISSED, False),
        ("ЖК", None, False),
        ("UNKNOWN", None, False),
    ],
)
def test_action_codes_map_to_system_event_definitions(
    code: str, definition_id: object, is_disqualification: bool
) -> None:
    event = validate_sheet(sheet_payload(((1, "5:00", "white", 4, code),))).events[0]

    assert event.action_code == code
    assert event.mapped_event_definition_id == definition_id
    assert event.is_disqualification is is_disqualification
    assert event.is_team_event is (code == "ТА")


def test_every_action_code_has_a_mapping_decision() -> None:
    assert set(ACTION_EVENT_DEFINITION_IDS) == set(ProtocolActionCode)


def test_timeout_is_a_team_event_without_a_player_even_when_a_cap_was_read() -> None:
    event = validate_sheet(sheet_payload(((1, "5:00", "white", 4, "ТА"),))).events[0]

    assert event.is_team_event is True
    assert (event.cap_number, event.match_lineup_id, event.team_side) == (None, None, "home")
    assert "CAP_NUMBER_MISSING" not in event.issue_codes


# --------------------------------------------------------------------- lenient reading


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Г", "Г"),
        ("B", "В"),
        ("B3", "ВЗ"),
        ("вз.", "ВЗ"),
        ("Б З", "БЗ"),
        ("ЧK", "ЧК"),
        ("HP", "НР"),
        ("TA", "ТА"),
        ("ЖK", "ЖК"),
        ("", "UNKNOWN"),
        (None, "UNKNOWN"),
        ("G", "UNKNOWN"),
        ("UNKNOWN", "UNKNOWN"),
    ],
)
def test_latin_look_alikes_are_read_as_the_cyrillic_code(raw: str | None, expected: str) -> None:
    row = RawProtocolEvent.model_validate({**CLOCK_PERIOD_ROW, "action_code": raw})

    assert row.action_code == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(7, 7), ("07", 7), ("•", None), (".", None), ("", None), (None, None), (0, None), (-3, None)],
)
def test_cap_number_reading(raw: object, expected: int | None) -> None:
    row = RawProtocolEvent.model_validate({**CLOCK_PERIOD_ROW, "cap_number": raw})

    assert row.cap_number == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("white", "white"),
        ("Б", "white"),
        ("BLUE", "blue"),
        ("С", "blue"),
        ("C", "blue"),
        ("?", None),
    ],
)
def test_cap_color_reading(raw: str, expected: str | None) -> None:
    row = RawProtocolEvent.model_validate({**CLOCK_PERIOD_ROW, "cap_color": raw})

    assert row.cap_color == expected


def test_foul_mark_reading_and_null_lists() -> None:
    entry = ProtocolRosterEntry.model_validate(
        {"cap_number": 3, "foul_marks": ["x", "Х", "B", "п", "Ⓧ", "B3", "#"]}
    )
    empty = ProtocolRosterEntry.model_validate(
        {"cap_number": 3, "foul_marks": None, "goals_by_period": None}
    )

    assert entry.foul_marks == ["X", "X", "X", "П", "CIRCLED_X", "ВЗ", "UNKNOWN"]
    assert (empty.foul_marks, empty.goals_by_period) == ([], [])


# --------------------------------------------------------------------- request


def _request(**overrides: Any) -> ProtocolParseRequest:
    payload = {"studioSnapshot": studio_payload(), "imageBase64": image_base64()}
    return ProtocolParseRequest.model_validate(payload | overrides)


def test_request_defaults_and_team_names() -> None:
    request = _request()

    assert (request.image_mime_type, request.home_cap_color_hint) == ("image/jpeg", None)
    assert request.studio_snapshot.teams.home.name == HOME_TEAM
    assert request.image_base64 not in repr(request)


def test_data_uri_supplies_the_mime_type_unless_it_is_contradicted() -> None:
    uri = f"data:image/png;base64,{image_base64('PNG')}"

    assert _request(imageBase64=uri).image_mime_type == "image/png"
    assert _request(imageBase64=uri, imageMimeType="image/png").image_mime_type == "image/png"
    with pytest.raises(ValidationError, match="contradicts"):
        _request(imageBase64=uri, imageMimeType="image/webp")


@pytest.mark.parametrize(
    "overrides",
    [
        {"imageMimeType": "image/gif"},
        {"homeCapColorHint": "red"},
        {"homeCapColourHint": "white"},
        {"imageBase64": ""},
        {"imageBase64": "data:image/gif;base64,AAAA"},
        {"imageBase64": "data:image/png,AAAA"},
    ],
)
def test_request_rejects_unsupported_values_and_unknown_fields(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _request(**overrides)
