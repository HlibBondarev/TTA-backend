"""UUID-keyed sport-profile roles: seed drift guard, id-kind isolation and no name branching."""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from uuid import UUID

import pytest

from tests.support import SAMPLE_SNAPSHOT_PATH
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.ids import EventDefinitionId, PositionId
from video_analyzer.sport.profile import WaterPoloProfile

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SEED_PATH = _REPO_ROOT / "TTA.DataAccess" / "SQLScripts" / "03-Infrastructure-and-Seed.sql"
_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "video_analyzer"

_SPORT_ID_PATTERN = re.compile(r"wp_sport_id\s+uuid\s*:=\s*'([0-9a-f-]{36})'")
_POSITION_PATTERN = re.compile(
    r"\('([0-9a-f-]{36})',\s*wp_sport_id,\s*'([^']*)',\s*'([^']*)',\s*(true|false)\)"
)
_EVENT_PATTERN = re.compile(
    r"\('([0-9a-f-]{36})',\s*wp_sport_id,\s*NULL,\s*'([^']*)',\s*'([^']*)',\s*(true|false),"
)
_EVENT_ROW_PATTERN = re.compile(r"\('([0-9a-f-]{36})',\s*wp_sport_id,\s*NULL,\s*(.+), NOW\(\)\)")
_SEED_COLUMNS = (
    *("name", "shortName", "isPositive", "isShot", "score", "defaultPosition"),
    *("foulImpact", "penaltyDurationSeconds", "isTeamEvent", "possessionChange", "isOwnGoal"),
    "isSoftDeleted",
)
_PAIR_PATTERN = re.compile(
    r"\(wp_sport_id,\s*'([0-9a-f-]{36})',\s*'([0-9a-f-]{36})',"
    r"\s*(true|false),\s*(true|false),\s*(true|false)\)"
)
_PAIR_COLUMNS = (
    *("firstEventDefinitionId", "secondEventDefinitionId"),
    *("syncFieldMirrored", "syncShotLocation", "inferByProximity"),
)
_SQL_LITERALS = {"true": True, "false": False, "NULL": None}
# The database stores the number of ``PossessionChange``, the snapshot its name.
_POSSESSION_CHANGES = ("None", "Gained", "Lost")

# Module constant -> seed ``shortname`` (unique within the water polo seed).
_EVENT_CONSTANT_SHORT_NAMES: dict[str, str] = {
    "GOAL": "G",
    "STEAL": "ST",
    "KEY_PASS": "SP",
    "SHOT_ON_GOAL": "SOG",
    "SAVE": "ASV",
    "FIELD_BLOCK": "FB",
    "ASSIST": "A",
    "EXCLUSION_EARNED": "EE",
    "SPRINT_WON": "SW",
    "PENALTY_EARNED": "PE",
    "TIMEOUT": "TA",
    "GOAL_CONCEDED": "GC",
    "TURNOVER": "TO",
    "BAD_PASS": "BP",
    "PLAYER_BEATEN": "PB",
    "OFFENSIVE_FOUL": "OF",
    "MISSED_SHOT": "MS",
    "SHOT_BLOCKED": "SB",
    "GOALKEEPER_ERROR": "GKE",
    "EXCLUSION": "E",
    "BALL_UNDER": "BU",
    "SPRINT_LOST": "SL",
    "PENALTY_COMMITTED": "PC",
    "RED_CARD": "RC",
    "OWN_GOAL": "OG",
    "PENALTY_MISSED": "PM",
    "WEAK_SHOT_ON_GOAL": "WSG",
}


def _seed_text() -> str:
    assert _SEED_PATH.is_file(), f"Seed script not found at {_SEED_PATH}"
    return _SEED_PATH.read_text(encoding="utf-8-sig")


def _seed_events() -> dict[str, tuple[UUID, bool]]:
    """Map seed ``shortname`` -> (id, is_positive) of the water polo system definitions."""
    rows = _EVENT_PATTERN.findall(_seed_text())
    events = {short: (UUID(raw_id), polarity == "true") for raw_id, _, short, polarity in rows}
    assert len(events) == len(rows), "Seed short names must be unique per sport."
    return events


def _sql_value(text: str) -> object:
    if text in _SQL_LITERALS:
        return _SQL_LITERALS[text]
    return text.strip("'") if text.startswith("'") else int(text)


def _seed_rows() -> dict[str, dict[str, object]]:
    """Map seed event id -> all seeded columns, named like the .NET snapshot fields."""
    rows = {
        event_id: dict(
            zip(_SEED_COLUMNS, map(_sql_value, columns.split(", ")), strict=True), id=event_id
        )
        for event_id, columns in _EVENT_ROW_PATTERN.findall(_seed_text())
    }
    for row in rows.values():
        row["possessionChange"] = _POSSESSION_CHANGES[row["possessionChange"]]
    return rows


def _seed_pairs() -> list[dict[str, object]]:
    """Return the seeded event definition pairs, named like the .NET snapshot fields."""
    return [
        dict(zip(_PAIR_COLUMNS, (*ids, *map(_sql_value, flags)), strict=True))
        for *ids, sync_field, sync_shot, proximity in _PAIR_PATTERN.findall(_seed_text())
        for flags in [(sync_field, sync_shot, proximity)]
    ]


def _short_names_with(field: str, value: object) -> set[object]:
    return {row["shortName"] for row in _seed_rows().values() if row[field] == value}


def _seed_position_ids_by_short_name() -> dict[str, UUID]:
    rows = _POSITION_PATTERN.findall(_seed_text())
    return {short: UUID(raw_id) for raw_id, _, short, _ in rows}


def _sample_snapshot() -> dict[str, list[dict[str, object]]]:
    return json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------- seed drift guard


def test_seed_sport_id_matches_the_water_polo_profile() -> None:
    match = _SPORT_ID_PATTERN.search(_seed_text())

    assert match is not None
    assert UUID(match.group(1)) == wp.SPORT_ID == WaterPoloProfile().sport_id


def test_seed_event_allowlist_matches_the_water_polo_profile() -> None:
    events = _seed_events()
    positive = {event_id for event_id, is_positive in events.values() if is_positive}
    negative = {event_id for event_id, is_positive in events.values() if not is_positive}

    assert len(positive) == 11
    assert len(negative) == 16
    assert wp.POSITIVE_EVENT_DEFINITION_IDS == positive
    assert wp.NEGATIVE_EVENT_DEFINITION_IDS == negative
    assert WaterPoloProfile().system_event_definition_ids == positive | negative


@pytest.mark.parametrize(("constant", "short_name"), sorted(_EVENT_CONSTANT_SHORT_NAMES.items()))
def test_seed_role_event_ids_match_their_named_constants(constant: str, short_name: str) -> None:
    seed_id, _ = _seed_events()[short_name]

    assert getattr(wp, constant) == seed_id


def test_sample_snapshot_carries_the_seeded_definitions_field_by_field() -> None:
    snapshot = json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))["eventDefinitions"]
    seeded = _seed_rows()

    assert len(snapshot) == len(seeded) == len(wp.SYSTEM_EVENT_DEFINITION_IDS)
    for definition in snapshot:
        row = seeded[definition["id"]]
        assert definition == {field: row[field] for field in definition}


def test_the_seed_tells_which_team_has_the_ball_afterwards() -> None:
    assert _short_names_with("possessionChange", "Gained") == {"ST", "SW"}
    assert _short_names_with("possessionChange", "Lost") == {"TO", "BP", "OF", "BU", "SL"}
    assert _short_names_with("isOwnGoal", True) == {"OG"}


def test_sample_snapshot_carries_the_seeded_pairs() -> None:
    seeded = _seed_pairs()

    assert len(seeded) == 9
    assert _sample_snapshot()["eventDefinitionPairs"] == sorted(
        seeded, key=lambda pair: [str(pair[column]) for column in _PAIR_COLUMNS[:2]]
    )


def test_seeded_pairs_are_stored_once_in_canonical_order() -> None:
    pairs = [
        (UUID(str(pair["firstEventDefinitionId"])), UUID(str(pair["secondEventDefinitionId"])))
        for pair in _seed_pairs()
    ]

    assert all(first < second for first, second in pairs)
    assert len(set(pairs)) == len(pairs)
    assert {item for pair in pairs for item in pair} <= wp.SYSTEM_EVENT_DEFINITION_IDS


def test_the_seed_and_the_sample_snapshot_mark_the_same_goalkeeper_position() -> None:
    rows = _POSITION_PATTERN.findall(_seed_text())
    seeded = {raw_id: is_goalkeeper == "true" for raw_id, _, _, is_goalkeeper in rows}
    lineup = _sample_snapshot()["lineup"]

    assert {UUID(raw_id) for raw_id, is_keeper in seeded.items() if is_keeper} == {
        wp.GOALKEEPER_POSITION_ID
    }
    assert [player["isGoalkeeper"] for player in lineup] == [
        seeded[str(player["positionId"])] for player in lineup
    ]


def test_shot_event_ids_are_the_seeded_shot_definitions() -> None:
    shots = {UUID(event_id) for event_id, row in _seed_rows().items() if row["isShot"]}

    assert WaterPoloProfile().shot_event_ids == shots


def test_save_is_a_seeded_shot_whose_goalkeeper_never_releases_the_ball() -> None:
    profile = WaterPoloProfile()
    snapshot = json.loads(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"))["eventDefinitions"]
    save = next(definition for definition in snapshot if definition["id"] == str(wp.SAVE))

    assert _seed_rows()[str(wp.SAVE)]["isShot"] is True
    assert save["isShot"] is True
    assert wp.SAVE in profile.shot_event_ids
    assert profile.is_strict_goalkeeper_event(wp.SAVE)
    assert profile.shot_stop_event_ids == {wp.SAVE}


def test_the_default_exclusion_duration_is_the_seeded_one() -> None:
    seeded = _seed_rows()[str(wp.EXCLUSION)]["penaltyDurationSeconds"]

    assert WaterPoloProfile().goalkeeper_exclusion_lookback_sec == pytest.approx(seeded)


def test_penalty_missed_is_seeded_as_an_unscored_shot_without_a_foul() -> None:
    assert _seed_rows()[str(wp.PENALTY_MISSED)] == {
        "id": "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f86",
        "name": "Penalty Missed",
        "shortName": "PM",
        "isPositive": False,
        "isShot": True,
        "score": 0,
        "defaultPosition": 15,
        "foulImpact": 0,
        "penaltyDurationSeconds": None,
        "isTeamEvent": False,
        "possessionChange": "None",
        "isOwnGoal": False,
        "isSoftDeleted": False,
    }
    assert WaterPoloProfile().event_polarity(wp.PENALTY_MISSED) is False


def test_weak_shot_on_goal_is_seeded_as_an_unscored_negative_shot() -> None:
    assert _seed_rows()[str(wp.WEAK_SHOT_ON_GOAL)] == {
        "id": "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f87",
        "name": "Weak Shot on Goal",
        "shortName": "WSG",
        "isPositive": False,
        "isShot": True,
        "score": 0,
        "defaultPosition": 16,
        "foulImpact": 0,
        "penaltyDurationSeconds": None,
        "isTeamEvent": False,
        "possessionChange": "None",
        "isOwnGoal": False,
        "isSoftDeleted": False,
    }
    assert WaterPoloProfile().event_polarity(wp.WEAK_SHOT_ON_GOAL) is False


def test_every_role_id_is_a_system_event_definition() -> None:
    profile = WaterPoloProfile()
    role_ids = (
        profile.goalkeeper_event_ids
        | profile.conceded_event_ids
        | profile.field_only_event_ids
        | frozenset().union(*profile.verifier_confusable_sets)
        | frozenset(profile.polarity_example_ids or ())
    )

    assert role_ids <= profile.system_event_definition_ids


def test_seed_goalkeeper_position_id_matches_the_water_polo_profile() -> None:
    goalkeeper_id = _seed_position_ids_by_short_name()["GK"]

    assert goalkeeper_id == wp.GOALKEEPER_POSITION_ID
    assert WaterPoloProfile().goalkeeper_position_ids == frozenset({goalkeeper_id})


# ---------------------------------------------------------------------- id-kind isolation

_REMOVED_EVENT_SHORT_NAMES = (
    *("DA", "FT", "CAS", "PEO", "PED", "STO", "STD", "CAC"),
    *("RC18", "RC4M", "RCP"),
)
# Split red cards that the seed only soft-deletes on upgraded databases.
_RETIRED_RED_CARD_SUFFIXES = ("83", "84")

# Position UUIDs that the seed also uses as event definition ids: suffix -> (position, event).
_COLLIDING_SUFFIXES: dict[str, tuple[str, str]] = {
    "62": ("CF", "SW"),
    "63": ("CB", "PE"),
    "64": ("D", "TO"),
    "65": ("W", "BP"),
}


def _shared_uuid(suffix: str) -> UUID:
    return UUID(f"6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f{suffix}")


def test_pruned_event_definitions_are_absent_from_the_seed_and_the_profile() -> None:
    events = _seed_events()

    assert set(_REMOVED_EVENT_SHORT_NAMES).isdisjoint(events)
    for constant in ("DRIBBLE_ADVANCE", "COUNTER_ATTACK_STOPPED", "POSITIONAL_ERROR_OFFENSE"):
        assert not hasattr(wp, constant)


@pytest.mark.parametrize("suffix", _RETIRED_RED_CARD_SUFFIXES)
def test_retired_red_card_is_named_by_the_seed_but_is_not_a_system_definition(suffix: str) -> None:
    retired_id = _shared_uuid(suffix)

    # The soft-delete statement names the id without looking like a seeded catalog row.
    assert str(retired_id) in _seed_text()
    assert retired_id not in {event_id for event_id, _ in _seed_events().values()}
    assert EventDefinitionId(retired_id) not in WaterPoloProfile().system_event_definition_ids


def test_goalkeeper_position_uuid_is_no_longer_an_event_definition_id() -> None:
    goalkeeper_id = _seed_position_ids_by_short_name()["GK"]

    assert goalkeeper_id == wp.GOALKEEPER_POSITION_ID
    assert goalkeeper_id not in {event_id for event_id, _ in _seed_events().values()}
    assert EventDefinitionId(goalkeeper_id) not in WaterPoloProfile().system_event_definition_ids


@pytest.mark.parametrize(("suffix", "short_names"), sorted(_COLLIDING_SUFFIXES.items()))
def test_position_uuid_collides_with_an_event_definition_in_the_seed(
    suffix: str, short_names: tuple[str, str]
) -> None:
    position_short_name, event_short_name = short_names

    assert _seed_position_ids_by_short_name()[position_short_name] == _shared_uuid(suffix)
    assert _seed_events()[event_short_name][0] == _shared_uuid(suffix)


@pytest.mark.parametrize("suffix", sorted(_COLLIDING_SUFFIXES))
def test_colliding_uuid_is_resolved_per_identifier_kind(suffix: str) -> None:
    shared = _shared_uuid(suffix)
    profile = WaterPoloProfile()

    # As a positionId it is a field position, never a goalkeeper.
    assert not profile.is_goalkeeper(PositionId(shared))
    # As an eventDefinitionId it is a field event with no goalkeeper or conceded role.
    event_id = EventDefinitionId(shared)
    assert event_id in profile.system_event_definition_ids
    assert not profile.is_goalkeeper_event(event_id)
    assert not profile.is_conceded_event(event_id)


def test_utility_position_uuid_is_no_longer_an_event_definition_id() -> None:
    utility_id = _seed_position_ids_by_short_name()["UTL"]

    assert EventDefinitionId(utility_id) not in WaterPoloProfile().system_event_definition_ids
    assert not WaterPoloProfile().is_goalkeeper(PositionId(utility_id))


def test_role_maps_hold_only_their_own_identifier_kind() -> None:
    profile = WaterPoloProfile()
    event_roles = (
        profile.goalkeeper_event_ids | profile.conceded_event_ids | profile.field_only_event_ids
    )

    assert wp.GOALKEEPER_POSITION_ID not in event_roles
    assert wp.GOALKEEPER_POSITION_ID not in profile.system_event_definition_ids
    assert profile.goalkeeper_position_ids.isdisjoint(event_roles)
    assert profile.goalkeeper_position_ids.isdisjoint(profile.system_event_definition_ids)


# ---------------------------------------------------------------------- no name branching

_ROLE_PACKAGES = ("sport", "pass1", "pass2", "verifier")
_FORBIDDEN_ATTRIBUTES = frozenset(
    {"name", "short_name", "position_name", "position_short_name", "prompt_code"}
)
# Prompt-code ordering (not a role check) sorts definitions by their display names.
_ALLOWED_FUNCTIONS = frozenset({("sport/events.py", "_sort_key")})


class _NameBranchFinder(ast.NodeVisitor):
    """Collect comparisons, conditions and ``casefold()`` calls that read display names."""

    def __init__(self, relative_path: str) -> None:
        self._path = relative_path
        self._functions: list[str] = []
        self.findings: list[str] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._functions.append(node.name)
        self.generic_visit(node)
        self._functions.pop()

    def visit_Compare(self, node: ast.Compare) -> None:
        self._check(node, node)
        self.generic_visit(node)

    def visit_If(self, node: ast.If) -> None:
        self._check(node.test, node)
        self.generic_visit(node)

    def visit_IfExp(self, node: ast.IfExp) -> None:
        self._check(node.test, node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Attribute) and node.func.attr == "casefold":
            self._check(node, node)
        self.generic_visit(node)

    def _check(self, expression: ast.AST, anchor: ast.AST) -> None:
        function = self._functions[-1] if self._functions else "<module>"
        if (self._path, function) in _ALLOWED_FUNCTIONS:
            return
        for sub in ast.walk(expression):
            if isinstance(sub, ast.Attribute) and sub.attr in _FORBIDDEN_ATTRIBUTES:
                self.findings.append(f"{self._path}:{anchor.lineno} {function} reads .{sub.attr}")


def test_role_checks_never_branch_on_display_names_or_prompt_codes() -> None:
    findings: list[str] = []
    for package in _ROLE_PACKAGES:
        for path in sorted((_SRC_ROOT / package).rglob("*.py")):
            relative = path.relative_to(_SRC_ROOT).as_posix()
            finder = _NameBranchFinder(relative)
            finder.visit(ast.parse(path.read_text(encoding="utf-8")))
            findings.extend(finder.findings)

    assert findings == []
