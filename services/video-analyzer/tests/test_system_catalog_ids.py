"""UUID-keyed sport-profile roles: seed drift guard, id-kind isolation and no name branching."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from uuid import UUID

import pytest

from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.ids import EventDefinitionId, PositionId
from video_analyzer.sport.profile import WaterPoloProfile

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SEED_PATH = _REPO_ROOT / "TTA.DataAccess" / "SQLScripts" / "03-Infrastructure-and-Seed.sql"
_SRC_ROOT = Path(__file__).resolve().parents[1] / "src" / "video_analyzer"

_SPORT_ID_PATTERN = re.compile(r"wp_sport_id\s+uuid\s*:=\s*'([0-9a-f-]{36})'")
_POSITION_PATTERN = re.compile(r"\('([0-9a-f-]{36})',\s*wp_sport_id,\s*'([^']*)',\s*'([^']*)'\)")
_EVENT_PATTERN = re.compile(
    r"\('([0-9a-f-]{36})',\s*wp_sport_id,\s*NULL,\s*'([^']*)',\s*'([^']*)',\s*(true|false),"
)

# Module constant -> seed ``shortname`` (unique within the water polo seed).
_EVENT_CONSTANT_SHORT_NAMES: dict[str, str] = {
    "GOAL": "G",
    "STEAL": "ST",
    "KEY_PASS": "SP",
    "DRIBBLE_ADVANCE": "DA",
    "SHOT_ON_GOAL": "SOG",
    "SAVE": "ASV",
    "FIELD_BLOCK": "FB",
    "ASSIST": "A",
    "FAST_TRANSITION": "FT",
    "EXCLUSION_EARNED": "EE",
    "COUNTER_ATTACK_STOPPED": "CAS",
    "SPRINT_WON": "SW",
    "PENALTY_EARNED": "PE",
    "GOAL_CONCEDED": "GC",
    "TURNOVER": "TO",
    "BAD_PASS": "BP",
    "POSITIONAL_ERROR_OFFENSE": "PEO",
    "POSITIONAL_ERROR_DEFENSE": "PED",
    "PLAYER_BEATEN": "PB",
    "OFFENSIVE_FOUL": "OF",
    "MISSED_SHOT": "MS",
    "SHOT_BLOCKED": "SB",
    "GOALKEEPER_ERROR": "GKE",
    "EXCLUSION": "E",
    "SLOW_TRANSITION_OFFENSE": "STO",
    "SLOW_TRANSITION_DEFENSE": "STD",
    "COUNTER_ATTACK_CONCEDED": "CAC",
    "BALL_UNDER": "BU",
    "SPRINT_LOST": "SL",
    "PENALTY_COMMITTED": "PC",
    "RED_CARD_18S": "RC18",
    "RED_CARD_4MIN": "RC4M",
    "RED_CARD_PENALTY": "RCP",
    "OWN_GOAL": "OG",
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


def _seed_position_ids_by_short_name() -> dict[str, UUID]:
    return {short: UUID(raw_id) for raw_id, _, short in _POSITION_PATTERN.findall(_seed_text())}


# ---------------------------------------------------------------------- seed drift guard


def test_seed_sport_id_matches_the_water_polo_profile() -> None:
    match = _SPORT_ID_PATTERN.search(_seed_text())

    assert match is not None
    assert UUID(match.group(1)) == wp.SPORT_ID == WaterPoloProfile().sport_id


def test_seed_event_allowlist_matches_the_water_polo_profile() -> None:
    events = _seed_events()
    positive = {event_id for event_id, is_positive in events.values() if is_positive}
    negative = {event_id for event_id, is_positive in events.values() if not is_positive}

    assert len(positive) == 13
    assert len(negative) == 21
    assert wp.POSITIVE_EVENT_DEFINITION_IDS == positive
    assert wp.NEGATIVE_EVENT_DEFINITION_IDS == negative
    assert WaterPoloProfile().system_event_definition_ids == positive | negative


@pytest.mark.parametrize(("constant", "short_name"), sorted(_EVENT_CONSTANT_SHORT_NAMES.items()))
def test_seed_role_event_ids_match_their_named_constants(constant: str, short_name: str) -> None:
    seed_id, _ = _seed_events()[short_name]

    assert getattr(wp, constant) == seed_id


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

_COLLIDING_UUID = UUID("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f61")


def test_goalkeeper_position_uuid_collides_with_counter_attack_stopped_in_the_seed() -> None:
    assert _seed_position_ids_by_short_name()["GK"] == _COLLIDING_UUID
    assert _seed_events()["CAS"][0] == _COLLIDING_UUID


def test_colliding_uuid_is_resolved_per_identifier_kind() -> None:
    profile = WaterPoloProfile()

    # As a positionId it is the goalkeeper position.
    assert profile.is_goalkeeper(PositionId(_COLLIDING_UUID))
    # As an eventDefinitionId it is Counter-Attack Stopped: a field event with no goalkeeper,
    # conceded or field-only role.
    event_id = EventDefinitionId(_COLLIDING_UUID)
    assert event_id in profile.system_event_definition_ids
    assert not profile.is_goalkeeper_event(event_id)
    assert not profile.is_conceded_event(event_id)
    assert not profile.is_field_only_event(event_id)
    assert profile.expected_actor_cap_color(event_id, "white") == "white"


@pytest.mark.parametrize("suffix", ["62", "63", "64", "65", "66"])
def test_other_colliding_position_uuids_are_never_goalkeepers(suffix: str) -> None:
    shared = UUID(f"6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f{suffix}")
    profile = WaterPoloProfile()

    assert shared in _seed_position_ids_by_short_name().values()
    assert EventDefinitionId(shared) in profile.system_event_definition_ids
    assert not profile.is_goalkeeper(PositionId(shared))


def test_role_maps_hold_only_their_own_identifier_kind() -> None:
    profile = WaterPoloProfile()
    event_roles = (
        profile.goalkeeper_event_ids | profile.conceded_event_ids | profile.field_only_event_ids
    )

    assert wp.GOALKEEPER_POSITION_ID not in event_roles
    assert profile.goalkeeper_position_ids.isdisjoint(event_roles)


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
