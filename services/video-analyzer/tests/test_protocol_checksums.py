"""The four deterministic protocol checksums and the structural checks (offline)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import pytest

from tests.protocol_support import (
    CLEAN_ROWS,
    Row,
    lineup_id,
    player,
    sheet_payload,
    studio_payload,
    studio_snapshot,
    validate_sheet,
)
from video_analyzer.studio.protocol_models import ProtocolChecksumName
from video_analyzer.studio.protocol_validator import ValidatedProtocol

CLOCK = "clock_monotonic"
SCORE = "running_score_continuity"
GOALS = "player_goal_tallies"
FOULS = "player_foul_counts"


def _codes(result: ValidatedProtocol) -> list[str]:
    return [issue.code for issue in result.report.issues]


def _find(result: ValidatedProtocol, code: str) -> list[Any]:
    return [issue for issue in result.report.issues if issue.code == code]


def _failed(result: ValidatedProtocol) -> set[str]:
    return {check.name for check in result.report.checksums if not check.passed}


def _clock_rows(*clocks: str, period: int = 1) -> tuple[Row, ...]:
    return tuple((period, clock, "white", 4 + index, "В") for index, clock in enumerate(clocks))


def _flagged_rows(result: ValidatedProtocol, code: str) -> list[int]:
    return [event.row_index for event in result.events if code in event.issue_codes]


# --------------------------------------------------------------------- clean sheet


def test_clean_four_period_sheet_passes_every_checksum() -> None:
    result = validate_sheet(sheet_payload())

    assert result.report.issues == []
    assert result.report.is_valid is True
    assert [check.name for check in result.report.checksums] == list(ProtocolChecksumName)
    assert all(check.passed for check in result.report.checksums)
    assert not any(event.needs_review for event in result.events)
    assert [event.row_index for event in result.events] == list(range(len(CLEAN_ROWS)))


def test_report_counts_errors_and_warnings_per_checksum() -> None:
    sheet = sheet_payload()
    sheet["events"][1]["clock"] = "??"
    player(sheet, "white", 4)["foul_marks"] = ["X", "П"]

    report = validate_sheet(sheet).report

    by_name = {check.name: check for check in report.checksums}
    assert (by_name[CLOCK].error_count, by_name[CLOCK].warning_count) == (1, 0)
    assert (by_name[FOULS].error_count, by_name[FOULS].warning_count) == (0, 1)
    assert by_name[FOULS].passed is True
    assert (report.is_valid, report.error_count, report.warning_count) == (False, 1, 1)


# --------------------------------------------------------------------- 1. clock_monotonic


@pytest.mark.parametrize(
    ("clocks", "flagged"),
    [
        (("7:20", "6:43", "6:55", "6:10"), [2]),
        (("6:43", "6:55"), [1]),
        (("2:12", "7:35", "1:19"), [1]),
        (("4:00", "2:12", "7:35", "1:19"), [2]),
        # A clock misread too low is the culprit itself, not the correct rows after it.
        (("7:50", "1:35", "7:10", "6:50"), [1]),
        (("8:00", "6:20", "6:20", "6:20", "0:00"), []),
        (("7:00", "7:30", "6:00", "6:30", "5:00"), [1, 3]),
    ],
)
def test_clock_jumps_flag_only_the_rows_that_break_the_countdown(
    clocks: Sequence[str], flagged: list[int]
) -> None:
    result = validate_sheet(sheet_payload(_clock_rows(*clocks)))

    assert _flagged_rows(result, "CLOCK_NON_MONOTONIC") == flagged
    assert (CLOCK in _failed(result)) is bool(flagged)
    assert _failed(result) <= {CLOCK}


def test_clock_restarts_in_every_period() -> None:
    rows = (*_clock_rows("0:10"), *_clock_rows("7:55", period=2))

    assert "CLOCK_NON_MONOTONIC" not in _codes(validate_sheet(sheet_payload(rows)))


@pytest.mark.parametrize(("clock", "clean_time"), [("8:00", 0), ("0:00", 480), ("6:43", 77)])
def test_boundary_clocks_are_valid_and_yield_the_elapsed_clean_time(
    clock: str, clean_time: int
) -> None:
    result = validate_sheet(sheet_payload(_clock_rows(clock)))

    assert result.events[0].normalized_match_time_sec == clean_time
    assert CLOCK not in _failed(result)


@pytest.mark.parametrize("clock", ["8:01", "9:30", "12:00"])
def test_out_of_range_clock_is_an_error_without_a_clean_time(clock: str) -> None:
    result = validate_sheet(sheet_payload(_clock_rows("7:00", clock, "6:00")))

    assert _flagged_rows(result, "CLOCK_OUT_OF_RANGE") == [1]
    # The impossible clock takes no part in the order check of its neighbours.
    assert "CLOCK_NON_MONOTONIC" not in _codes(result)
    assert result.events[1].clock_seconds is not None
    assert result.events[1].normalized_match_time_sec is None


@pytest.mark.parametrize("clock", [None, "", "7:6", "7:60", "735", "7.35", "-1:20", "x:10"])
def test_unreadable_clock_is_a_parse_error(clock: str | None) -> None:
    sheet = sheet_payload(_clock_rows("7:00", "6:30", "6:00"))
    sheet["events"][1]["clock"] = clock

    result = validate_sheet(sheet)

    assert _flagged_rows(result, "CLOCK_PARSE_ERROR") == [1]
    assert result.events[1].clock_seconds is None
    assert result.events[1].normalized_match_time_sec is None


@pytest.mark.parametrize("period", [0, 5, 9])
def test_period_that_does_not_exist_is_an_error(period: int) -> None:
    rows = (*_clock_rows("5:00"), *_clock_rows("4:00", period=period))

    result = validate_sheet(sheet_payload(rows))

    assert _flagged_rows(result, "PERIOD_SEQUENCE_INVALID") == [1]
    assert CLOCK in _failed(result)


def test_period_going_backwards_is_an_error() -> None:
    rows = (
        (1, "5:00", "white", 4, "В"),
        (2, "5:00", "white", 5, "В"),
        (1, "4:00", "white", 6, "В"),
    )

    result = validate_sheet(sheet_payload(rows))

    assert _flagged_rows(result, "PERIOD_SEQUENCE_INVALID") == [2]


# --------------------------------------------------------------------- 2. running_score_continuity


def _goal_rows(sheet: dict[str, Any]) -> list[int]:
    return [i for i, event in enumerate(sheet["events"]) if event["action_code"] == "Г"]


def test_one_misread_running_score_is_reported_once_without_cascading() -> None:
    sheet = sheet_payload()
    wrong = _goal_rows(sheet)[2]
    sheet["events"][wrong]["running_score"] = "2-7"

    result = validate_sheet(sheet)

    assert _flagged_rows(result, "RUNNING_SCORE_MISMATCH") == [wrong]
    assert _failed(result) == {SCORE}
    assert "expected 2-1" in _find(result, "RUNNING_SCORE_MISMATCH")[0].message


def test_missing_goal_row_breaks_the_score_once_and_every_related_total() -> None:
    sheet = sheet_payload()
    lost = _goal_rows(sheet)[1]
    following = sheet["events"][_goal_rows(sheet)[2]]
    del sheet["events"][lost]

    result = validate_sheet(sheet)

    mismatches = _find(result, "RUNNING_SCORE_MISMATCH")
    assert len(mismatches) == 1
    row = result.events[mismatches[0].row_indexes[0]]
    assert (row.clock, row.running_score) == (following["clock"], following["running_score"])
    period_issue = _find(result, "PERIOD_SCORE_MISMATCH")
    assert [(i.cap_color, i.period_number) for i in period_issue] == [("white", 1)]
    assert [i.cap_color for i in _find(result, "FINAL_SCORE_MISMATCH")] == ["white"]
    tally = _find(result, "PLAYER_GOAL_TALLY_MISMATCH")
    assert [(i.cap_color, i.cap_number, i.period_number) for i in tally] == [("white", 5, 1)]


@pytest.mark.parametrize("text", [None, "", "2", "abc"])
def test_goal_without_a_readable_score_is_an_error(text: str | None) -> None:
    sheet = sheet_payload()
    goal = _goal_rows(sheet)[1]
    sheet["events"][goal]["running_score"] = text

    result = validate_sheet(sheet)

    assert _codes(result) == ["MISSING_RUNNING_SCORE"]
    assert _flagged_rows(result, "MISSING_RUNNING_SCORE") == [goal]
    assert result.report.is_valid is False


def test_non_goal_row_may_repeat_but_not_change_the_score() -> None:
    sheet = sheet_payload()
    exclusion = 2
    sheet["events"][exclusion]["running_score"] = "1-0"
    assert validate_sheet(sheet).report.issues == []

    sheet["events"][exclusion]["running_score"] = "1-1"
    result = validate_sheet(sheet)
    assert _flagged_rows(result, "RUNNING_SCORE_MISMATCH") == [exclusion]


def test_unreadable_score_on_a_non_goal_row_is_only_a_warning() -> None:
    sheet = sheet_payload()
    sheet["events"][0]["running_score"] = "~"

    result = validate_sheet(sheet)

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("MISSING_RUNNING_SCORE", "warning")
    ]


def test_running_score_is_white_blue_whichever_team_is_home() -> None:
    result = validate_sheet(sheet_payload(), hint="blue")

    first_goal = result.events[1]
    assert (first_goal.cap_color, first_goal.team_side) == ("white", "guest")
    assert (first_goal.white_score, first_goal.blue_score) == (1, 0)
    assert SCORE not in _failed(result)


def test_result_table_period_and_final_mismatch() -> None:
    sheet = sheet_payload()
    sheet["score_summary"]["blue"]["goals_by_period"][2] = 3
    sheet["score_summary"]["blue"]["total_goals"] = 6

    result = validate_sheet(sheet)

    assert _codes(result) == ["PERIOD_SCORE_MISMATCH", "FINAL_SCORE_MISMATCH"]
    assert all(issue.cap_color == "blue" for issue in result.report.issues)
    assert _find(result, "PERIOD_SCORE_MISMATCH")[0].period_number == 3
    assert _failed(result) == {SCORE}
    assert not any(event.needs_review for event in result.events)


def test_roster_total_mismatch_is_a_warning_and_blank_totals_are_skipped() -> None:
    sheet = sheet_payload()
    sheet["rosters"]["white"]["total_goals_by_period"] = [3, None]

    result = validate_sheet(sheet)

    assert [(i.code, i.severity, i.period_number) for i in result.report.issues] == [
        ("ROSTER_TOTAL_MISMATCH", "warning", 1)
    ]
    assert result.report.is_valid is True


def test_blank_result_table_is_reported_instead_of_passing_silently() -> None:
    sheet = sheet_payload()
    sheet["score_summary"]["white"] |= {"goals_by_period": [2, None], "total_goals": None}

    result = validate_sheet(sheet)

    issue = _find(result, "SCORE_SUMMARY_INCOMPLETE")[0]
    assert (issue.severity, issue.cap_color) == ("warning", "white")
    assert "period 2, period 3, period 4, total" in issue.message
    assert _codes(result) == ["SCORE_SUMMARY_INCOMPLETE"]


@pytest.mark.parametrize("total", [6, 9])
def test_final_total_may_be_written_with_or_without_shootout_goals(total: int) -> None:
    sheet = sheet_payload()
    sheet["score_summary"]["white"] |= {"shootout_goals": 3, "total_goals": total}

    assert validate_sheet(sheet).report.issues == []


def test_shootout_rows_are_compared_with_the_shootout_column() -> None:
    shootout = (5, "0:00", "white", 2, "Г")
    sheet = sheet_payload((*CLEAN_ROWS, shootout))
    sheet["events"][-1] |= {"clock": None, "running_score": None}
    sheet["score_summary"]["white"] |= {"shootout_goals": 1, "total_goals": 7}
    assert validate_sheet(sheet).report.issues == []

    sheet["score_summary"]["white"]["shootout_goals"] = 2
    issue = _find(validate_sheet(sheet), "PERIOD_SCORE_MISMATCH")[0]
    assert (issue.period_number, issue.cap_color) == (5, "white")


def test_shootout_goal_of_one_team_enables_the_comparison_of_both() -> None:
    sheet = sheet_payload((*CLEAN_ROWS, (5, "0:00", "blue", 9, "Г")))
    sheet["events"][-1] |= {"clock": None, "running_score": None}
    sheet["score_summary"]["white"] |= {"shootout_goals": 1, "total_goals": 7}
    sheet["score_summary"]["blue"] |= {"shootout_goals": 1, "total_goals": 5}

    result = validate_sheet(sheet)

    assert _codes(result) == ["PERIOD_SCORE_MISMATCH"]
    issue = result.report.issues[0]
    assert (issue.period_number, issue.cap_color) == (5, "white")


def test_missed_shootout_attempt_is_not_an_orphan_penalty() -> None:
    shootout: tuple[Row, ...] = ((5, "0:00", "white", 2, "Г"), (5, "0:00", "blue", 8, "НР"))
    sheet = sheet_payload((*CLEAN_ROWS, *shootout))
    for event in sheet["events"][-2:]:
        event |= {"clock": None, "running_score": None}
    sheet["score_summary"]["white"] |= {"shootout_goals": 1, "total_goals": 7}

    assert validate_sheet(sheet).report.issues == []


# --------------------------------------------------------------------- 3. player_goal_tallies


def test_player_goal_tally_mismatch_flags_the_goal_rows_of_that_player_and_period() -> None:
    sheet = sheet_payload()
    player(sheet, "blue", 9)["goals_by_period"][1] = 2

    result = validate_sheet(sheet)

    assert _codes(result) == ["PLAYER_GOAL_TALLY_MISMATCH"]
    issue = result.report.issues[0]
    assert (issue.cap_color, issue.cap_number, issue.period_number) == ("blue", 9, 2)
    assert _flagged_rows(result, "PLAYER_GOAL_TALLY_MISMATCH") == [6]
    assert _failed(result) == {GOALS}


def test_tally_without_any_goal_row_and_goal_without_roster_row_are_errors() -> None:
    sheet = sheet_payload()
    player(sheet, "white", 14)["goals_by_period"] = [0, 0, 1, 0]
    del sheet["rosters"]["blue"]["players"][11 - 1]

    result = validate_sheet(sheet)

    found = [
        (i.cap_color, i.cap_number, i.period_number, i.row_indexes) for i in result.report.issues
    ]
    assert found == [("white", 14, 3, []), ("blue", 11, 3, [14])]


def test_illegible_tally_is_a_warning() -> None:
    sheet = sheet_payload()
    player(sheet, "white", 2)["goals_by_period"][0] = None

    result = validate_sheet(sheet)

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("PLAYER_GOAL_TALLY_MISMATCH", "warning")
    ]


@pytest.mark.parametrize("position", ["before", "after"])
def test_duplicate_roster_cap_fails_both_roster_checksums(position: str) -> None:
    sheet = sheet_payload()
    players = sheet["rosters"]["white"]["players"]
    duplicate = {"cap_number": 2, "foul_marks": ["X"], "goals_by_period": [9, 0, 0, 0]}
    players.insert(0 if position == "before" else len(players), duplicate)

    result = validate_sheet(sheet)

    # The order of the rows does not matter, and no row is picked for a misleading comparison.
    assert _codes(result) == ["DUPLICATE_ROSTER_CAP", "DUPLICATE_ROSTER_CAP"]
    assert [issue.checksum for issue in result.report.issues] == [GOALS, FOULS]
    assert {(i.severity, i.cap_color, i.cap_number) for i in result.report.issues} == {
        ("error", "white", 2)
    }
    assert _flagged_rows(result, "DUPLICATE_ROSTER_CAP") == [1, 10, 18]
    assert _failed(result) == {GOALS, FOULS}


def test_duplicate_roster_cap_is_reported_for_its_own_team_and_keeps_the_foul_limit() -> None:
    clocks = ("7:00", "6:00", "5:00", "4:00")
    sheet = sheet_payload(tuple((1, clock, "blue", 7, "В") for clock in clocks))
    sheet["rosters"]["blue"]["players"].append({"cap_number": 7})

    result = validate_sheet(sheet)

    assert {i.cap_color for i in _find(result, "DUPLICATE_ROSTER_CAP")} == {"blue"}
    assert _flagged_rows(result, "DUPLICATE_ROSTER_CAP") == [0, 1, 2, 3]
    assert _flagged_rows(result, "FOULS_EXCEED_MAX") == [0, 1, 2, 3]


# --------------------------------------------------------------------- 4. player_foul_counts


def test_foul_total_mismatch_is_an_error() -> None:
    sheet = sheet_payload()
    player(sheet, "white", 4)["foul_marks"] = ["X"]

    result = validate_sheet(sheet)

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("PLAYER_FOUL_COUNT_MISMATCH", "error")
    ]
    assert _flagged_rows(result, "PLAYER_FOUL_COUNT_MISMATCH") == [0, 13]
    assert "timeline 2 X, roster 1 X" in result.report.issues[0].message
    assert _failed(result) == {FOULS}


def test_foul_mark_without_any_foul_row_is_an_error() -> None:
    sheet = sheet_payload()
    player(sheet, "blue", 15)["foul_marks"] = ["П"]

    issue = validate_sheet(sheet).report.issues[0]

    assert (issue.code, issue.cap_number, issue.row_indexes) == (
        "PLAYER_FOUL_COUNT_MISMATCH",
        15,
        [],
    )


@pytest.mark.parametrize(
    ("cap", "marks"),
    [
        (4, ["X", "П"]),
        (4, ["X", "UNKNOWN"]),
        (4, ["X", "CIRCLED_X"]),
        # The timeline has П + ВЗ: an uncircled X misses the disqualification.
        (6, ["П", "X"]),
    ],
)
def test_same_foul_total_with_other_types_is_a_warning(cap: int, marks: list[str]) -> None:
    sheet = sheet_payload()
    player(sheet, "white", cap)["foul_marks"] = marks

    result = validate_sheet(sheet)

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("PLAYER_FOUL_TYPE_MISMATCH", "warning")
    ]
    assert result.report.is_valid is True


@pytest.mark.parametrize("mark", ["ВЗ", "CIRCLED_X", "БЗ"])
def test_any_disqualification_mark_matches_a_disqualification_row(mark: str) -> None:
    sheet = sheet_payload()
    player(sheet, "white", 6)["foul_marks"] = ["П", mark]

    assert validate_sheet(sheet).report.issues == []


def test_circled_last_exclusion_of_a_fouled_out_player_is_accepted() -> None:
    sheet = sheet_payload(tuple((1, clock, "blue", 7, "В") for clock in ("7:00", "6:00", "5:00")))
    player(sheet, "blue", 7)["foul_marks"] = ["X", "X", "CIRCLED_X"]

    assert validate_sheet(sheet).report.issues == []


DISMISSED = (1, "7:00", "blue", 7, "В"), (1, "5:00", "blue", 7, "ВЗ")


@pytest.mark.parametrize(
    ("rows", "marks"),
    [
        (DISMISSED, ["X", "X", "X"]),
        (DISMISSED[1:], ["X", "X", "X"]),
        (((1, "5:00", "blue", 7, "БЗ"),), ["X", "X", "X"]),
        (((1, "5:00", "blue", 7, "ЧК"),), ["X", "X", "CIRCLED_X"]),
        (((1, "5:00", "blue", 7, "ВЗ"), (1, "5:00", "blue", 7, "П")), ["П", "X", "X"]),
    ],
)
def test_boxes_padded_after_a_disqualification_are_accepted(
    rows: tuple[Row, ...], marks: list[str]
) -> None:
    sheet = sheet_payload(rows)
    player(sheet, "blue", 7)["foul_marks"] = marks

    result = validate_sheet(sheet)

    assert "PLAYER_FOUL_COUNT_MISMATCH" not in _codes(result)
    assert "PLAYER_FOUL_TYPE_MISMATCH" not in _codes(result)
    assert FOULS not in _failed(result)
    assert result.unplaced_roster_hints == []


@pytest.mark.parametrize(
    ("rows", "marks"),
    [
        # The roster has a penalty foul the timeline misses, and the other way round.
        (DISMISSED, ["X", "П", "X"]),
        (((1, "5:00", "blue", 7, "П"), (1, "4:00", "blue", 7, "ВЗ")), ["X", "X", "X"]),
        (DISMISSED, ["X", "X", "UNKNOWN"]),
    ],
)
def test_padded_boxes_with_other_penalties_are_a_type_warning(
    rows: tuple[Row, ...], marks: list[str]
) -> None:
    sheet = sheet_payload(rows)
    player(sheet, "blue", 7)["foul_marks"] = marks

    result = validate_sheet(sheet)

    issue = _find(result, "PLAYER_FOUL_TYPE_MISMATCH")[0]
    assert (issue.severity, issue.row_indexes) == ("warning", [0, 1])
    assert "PLAYER_FOUL_COUNT_MISMATCH" not in _codes(result)
    # The surplus is no accepted padding, so it is still worth looking for.
    assert len(result.unplaced_roster_hints) == 1


@pytest.mark.parametrize(
    ("rows", "marks"),
    [
        # Nobody was disqualified, so three marks need three rows.
        (((1, "7:00", "blue", 7, "В"), (1, "5:00", "blue", 7, "В")), ["X", "X", "X"]),
        # Not filled up to the limit of three.
        (DISMISSED[1:], ["X", "X"]),
        # More marks than boxes.
        (DISMISSED, ["X", "X", "X", "X"]),
        # Fewer marks than rows are never padding.
        (DISMISSED, ["X"]),
    ],
)
def test_other_foul_counts_are_still_an_error(rows: tuple[Row, ...], marks: list[str]) -> None:
    sheet = sheet_payload(rows)
    player(sheet, "blue", 7)["foul_marks"] = marks

    assert _codes(validate_sheet(sheet)) == ["PLAYER_FOUL_COUNT_MISMATCH"]


def test_padding_needs_a_foul_limit() -> None:
    configuration = studio_payload()["sportConfiguration"] | {"maxPersonalFouls": None}
    sheet = sheet_payload(DISMISSED)
    player(sheet, "blue", 7)["foul_marks"] = ["X", "X", "X"]

    result = validate_sheet(sheet, studio_snapshot(sportConfiguration=configuration))

    assert _codes(result) == ["PLAYER_FOUL_COUNT_MISMATCH"]
    assert [hint.count for hint in result.unplaced_roster_hints] == [1]


def test_fouls_above_the_maximum_are_a_warning() -> None:
    clocks = ("7:00", "6:00", "5:00", "4:00")
    result = validate_sheet(sheet_payload(tuple((1, c, "blue", 7, "В") for c in clocks)))

    assert _codes(result) == ["FOULS_EXCEED_MAX", "ACTION_AFTER_DISQUALIFICATION"]
    assert {issue.severity for issue in result.report.issues} == {"warning"}
    assert _flagged_rows(result, "FOULS_EXCEED_MAX") == [0, 1, 2, 3]
    assert _flagged_rows(result, "ACTION_AFTER_DISQUALIFICATION") == [3]


def test_foul_limit_is_optional() -> None:
    configuration = studio_payload()["sportConfiguration"] | {"maxPersonalFouls": None}
    snapshot = studio_snapshot(sportConfiguration=configuration)
    clocks = ("7:00", "6:00", "5:00", "4:00")
    sheet = sheet_payload(tuple((1, c, "blue", 7, "В") for c in clocks))

    assert validate_sheet(sheet, snapshot).report.issues == []


@pytest.mark.parametrize("code", ["ВЗ", "БЗ", "ЧК"])
def test_action_after_a_disqualification_is_a_warning(code: str) -> None:
    rows: tuple[Row, ...] = (
        (1, "5:00", "white", 8, code),
        (1, "5:00", "blue", 8, "В"),
        (2, "3:00", "white", 8, "Г"),
    )

    result = validate_sheet(sheet_payload(rows))

    assert result.events[0].is_disqualification is True
    assert _codes(result) == ["ACTION_AFTER_DISQUALIFICATION"]
    # The other team's #8 is another player.
    assert _flagged_rows(result, "ACTION_AFTER_DISQUALIFICATION") == [2]


def test_disqualification_with_a_penalty_at_the_same_clock_is_one_incident() -> None:
    rows: tuple[Row, ...] = (
        (1, "5:00", "white", 8, "БЗ"),
        (1, "5:00", "white", 8, "П"),
        (1, "5:00", "blue", 2, "НР"),
    )

    assert validate_sheet(sheet_payload(rows)).report.issues == []


# --------------------------------------------------------------------- unplaced roster hints


@pytest.mark.parametrize(
    ("cap", "marks", "kind", "count"),
    [
        # Blue #14 has no foul row, blue #7 has В + ВЗ.
        (14, ["X"], "exclusion", 1),
        (14, ["X", "X"], "exclusion", 2),
        (14, ["П"], "penalty", 1),
        (14, ["CIRCLED_X"], "disqualification", 1),
        (14, ["ВЗ", "ЧК"], "disqualification", 2),
        (14, ["X", "П"], "foul", 2),
        (14, ["UNKNOWN"], "foul", 1),
        (7, ["X", "П", "ВЗ", "X"], "foul", 2),
        (7, ["X", "X", "X", "ВЗ"], "exclusion", 2),
        # Blue #10 has one П row, which takes the first of the two П marks.
        (10, ["П", "П"], "penalty", 1),
        (10, ["П", "X"], "exclusion", 1),
    ],
)
def test_surplus_roster_marks_become_a_hint_next_to_the_count_error(
    cap: int, marks: list[str], kind: str, count: int
) -> None:
    sheet = sheet_payload()
    player(sheet, "blue", cap)["foul_marks"] = marks

    result = validate_sheet(sheet)

    assert _codes(result) == ["PLAYER_FOUL_COUNT_MISMATCH"]
    hint = result.unplaced_roster_hints[0]
    assert len(result.unplaced_roster_hints) == 1
    assert (hint.team_side, hint.cap_color, hint.cap_number) == ("guest", "blue", cap)
    assert hint.match_lineup_id == lineup_id(2, cap)
    assert (hint.kind, hint.count) == (kind, count)
    assert hint.reason.startswith(f"Blue #{cap}: {count} foul mark(s)")


def test_hints_follow_the_cap_color_mapping_and_need_no_lineup() -> None:
    sheet = sheet_payload()
    player(sheet, "white", 14)["foul_marks"] = ["X"]
    player(sheet, "blue", 14)["foul_marks"] = ["П"]

    result = validate_sheet(sheet, studio_snapshot(homeLineup=[]), hint="blue")

    assert [
        (h.cap_color, h.team_side, h.match_lineup_id) for h in result.unplaced_roster_hints
    ] == [("white", "guest", lineup_id(2, 14)), ("blue", "home", None)]


def test_clean_sheet_and_missing_marks_give_no_hint() -> None:
    sheet = sheet_payload()
    assert validate_sheet(sheet).unplaced_roster_hints == []

    player(sheet, "blue", 7)["foul_marks"] = []
    result = validate_sheet(sheet)
    assert _codes(result) == ["PLAYER_FOUL_COUNT_MISMATCH"]
    assert result.unplaced_roster_hints == []


def test_duplicate_roster_cap_gives_no_hint() -> None:
    sheet = sheet_payload()
    sheet["rosters"]["blue"]["players"].append({"cap_number": 14, "foul_marks": ["X"]})

    result = validate_sheet(sheet)

    assert _codes(result) == ["DUPLICATE_ROSTER_CAP", "DUPLICATE_ROSTER_CAP"]
    assert result.unplaced_roster_hints == []


@pytest.mark.parametrize("cap", [0, -1])
def test_misread_roster_cap_is_reported_without_a_hint(cap: int) -> None:
    sheet = sheet_payload()
    sheet["rosters"]["blue"]["players"].append({"cap_number": cap, "foul_marks": ["X"]})

    result = validate_sheet(sheet)

    assert _codes(result) == ["PLAYER_FOUL_COUNT_MISMATCH"]
    assert result.unplaced_roster_hints == []


# --------------------------------------------------------------------- suggested action code

PENALTY_ROW: Row = (1, "5:00", "white", 6, "П")
UNREADABLE_ROW: Row = (1, "5:00", "blue", 8, "UNKNOWN")


@pytest.mark.parametrize("score", [None, "", " "])
def test_unreadable_code_after_an_opposing_penalty_suggests_a_missed_penalty(
    score: str | None,
) -> None:
    sheet = sheet_payload((PENALTY_ROW, UNREADABLE_ROW))
    sheet["events"][1]["running_score"] = score

    result = validate_sheet(sheet)

    penalty, event = result.events
    assert event.suggested_action_code == "НР"
    # The suggestion changes nothing else: the row stays unknown, wrong and in review.
    assert (event.action_code, event.mapped_event_definition_id) == ("UNKNOWN", None)
    assert (event.issue_codes, event.needs_review) == (["UNKNOWN_ACTION_CODE"], True)
    assert result.report.is_valid is False
    assert penalty.suggested_action_code is None


@pytest.mark.parametrize(
    "rows",
    [
        # Same team, another clock, another period, no penalty before it, a row in between.
        (PENALTY_ROW, (1, "5:00", "white", 8, "UNKNOWN")),
        (PENALTY_ROW, (1, "4:58", "blue", 8, "UNKNOWN")),
        (PENALTY_ROW, (2, "5:00", "blue", 8, "UNKNOWN")),
        ((1, "5:00", "white", 6, "В"), UNREADABLE_ROW),
        (UNREADABLE_ROW,),
        (PENALTY_ROW, (1, "5:00", "white", 4, "В"), UNREADABLE_ROW),
        # Unknown colors and unreadable clocks prove nothing.
        (PENALTY_ROW, (1, "5:00", None, 8, "UNKNOWN")),
        ((1, "5:00", None, 6, "П"), UNREADABLE_ROW),
        ((1, "?", "white", 6, "П"), (1, "?", "blue", 8, "UNKNOWN")),
        # A readable code needs no suggestion.
        (PENALTY_ROW, (1, "5:00", "blue", 8, "НР")),
        (PENALTY_ROW, (1, "5:00", "blue", 8, "В")),
    ],
)
def test_no_code_is_suggested_without_the_full_penalty_pattern(rows: tuple[Row, ...]) -> None:
    result = validate_sheet(sheet_payload(rows))

    assert [event.suggested_action_code for event in result.events] == [None] * len(rows)


@pytest.mark.parametrize("score", ["0-0", "0-1", "~"])
def test_no_code_is_suggested_for_a_row_with_a_score(score: str) -> None:
    sheet = sheet_payload((PENALTY_ROW, UNREADABLE_ROW))
    sheet["events"][1]["running_score"] = score

    assert validate_sheet(sheet).events[1].suggested_action_code is None


# --------------------------------------------------------------------- structural checks


def test_missing_code_after_a_penalty_is_an_error_and_leaves_the_penalty_open() -> None:
    sheet = sheet_payload()
    sheet["events"][8]["action_code"] = "UNKNOWN"

    result = validate_sheet(sheet)

    assert [(i.code, i.severity) for i in result.report.issues] == [
        ("UNKNOWN_ACTION_CODE", "error"),
        ("PENALTY_WITHOUT_OUTCOME", "warning"),
    ]
    assert result.events[8].issue_codes == ["UNKNOWN_ACTION_CODE"]
    assert result.events[8].mapped_event_definition_id is None
    assert result.events[7].issue_codes == ["PENALTY_WITHOUT_OUTCOME"]


@pytest.mark.parametrize(
    ("rows", "codes"),
    [
        (((1, "5:00", "white", 6, "П"), (1, "5:00", "blue", 8, "НР")), []),
        (((1, "5:00", "white", 6, "П"), (1, "5:00", "blue", 8, "Г")), []),
        (((1, "5:00", "white", 6, "П"),), ["PENALTY_WITHOUT_OUTCOME"]),
        (((1, "5:00", "blue", 8, "НР"),), ["ORPHAN_UNREALIZED_PENALTY"]),
        # Another clock, or a shot by the team that committed the foul, is not the outcome.
        (
            ((1, "5:00", "white", 6, "П"), (1, "4:58", "blue", 8, "НР")),
            ["PENALTY_WITHOUT_OUTCOME", "ORPHAN_UNREALIZED_PENALTY"],
        ),
        (
            ((1, "5:00", "white", 6, "П"), (1, "5:00", "white", 8, "НР")),
            ["PENALTY_WITHOUT_OUTCOME", "ORPHAN_UNREALIZED_PENALTY"],
        ),
        # One outcome cannot settle two penalties.
        (
            (
                (1, "5:00", "white", 6, "П"),
                (1, "5:00", "white", 7, "П"),
                (1, "5:00", "blue", 8, "НР"),
            ),
            ["PENALTY_WITHOUT_OUTCOME"],
        ),
    ],
)
def test_penalty_outcome_pairs(rows: tuple[Row, ...], codes: list[str]) -> None:
    result = validate_sheet(sheet_payload(rows))

    assert _codes(result) == codes
    assert result.report.is_valid is True


def test_timeout_boxes_are_compared_with_the_timeout_rows() -> None:
    sheet = sheet_payload()
    sheet["score_summary"]["white"]["timeout_periods"] = [2, 4]
    sheet["score_summary"]["blue"]["timeout_periods"] = []

    result = validate_sheet(sheet)

    issues = _find(result, "TIMEOUT_COUNT_MISMATCH")
    assert [(i.cap_color, i.severity) for i in issues] == [
        ("white", "warning"),
        ("blue", "warning"),
    ]
    assert _flagged_rows(result, "TIMEOUT_COUNT_MISMATCH") == [9, 17]


def test_missing_color_and_missing_cap_are_errors_on_their_rows() -> None:
    sheet = sheet_payload(((1, "7:00", "white", 4, "В"), (1, "6:00", "white", 5, "ЖК")))
    sheet["events"].append({"period_number": 1, "clock": "5:00", "action_code": "НР"})
    sheet["events"].append(
        {"period_number": 1, "clock": "4:00", "cap_color": "blue", "action_code": "ЖК"}
    )

    result = validate_sheet(sheet)

    assert result.events[2].issue_codes == [
        "CAP_COLOR_MISSING",
        "CAP_NUMBER_MISSING",
        "ORPHAN_UNREALIZED_PENALTY",
    ]
    # A yellow card may be shown to the bench, so it needs no cap number.
    assert result.events[3].issue_codes == []


def test_goal_of_unknown_color_may_continue_the_score_for_either_team() -> None:
    sheet = sheet_payload()
    sheet["events"][1]["cap_color"] = None

    result = validate_sheet(sheet)

    assert "RUNNING_SCORE_MISMATCH" not in _codes(result)
    assert _flagged_rows(result, "CAP_COLOR_MISSING") == [1]
    assert "PERIOD_SCORE_MISMATCH" in _codes(result)


def test_image_without_any_row_is_never_valid() -> None:
    result = validate_sheet({"header": {}, "rosters": {}, "events": [], "score_summary": {}})

    assert "NO_PROTOCOL_EVENTS" in _codes(result)
    assert result.report.is_valid is False
