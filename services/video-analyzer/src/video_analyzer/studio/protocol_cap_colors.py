"""Resolves which team wore white and which wore blue caps on a paper protocol."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from difflib import SequenceMatcher

from video_analyzer.schemas.request import LineupEntry, MatchStudioSnapshot, StudioTeamsSnapshot
from video_analyzer.studio.protocol_models import (
    BLUE,
    WHITE,
    CapColor,
    CapColorSource,
    ProtocolCapColorMapping,
    ProtocolHeader,
    ProtocolRosterEntry,
    ProtocolRosterSummaries,
    opposite_color,
)

# Team names: accept an assignment when its mean name similarity is high enough and clearly better
# than the swapped one.
MIN_TEAM_NAME_SIMILARITY = 0.7
MIN_TEAM_NAME_MARGIN = 0.1
# Rosters: accept an assignment confirmed by several players and by far more than the swapped one.
MIN_PLAYER_NAME_SIMILARITY = 0.75
MIN_ROSTER_MATCHES = 3
MIN_ROSTER_DOMINANCE = 2

_HINT_CONFIDENCE = 1.0
_DEFAULT_CONFIDENCE = 0.0
_CONFIDENCE_DECIMALS = 3

# The sheet is written in Ukrainian while TTA may store either alphabet: compare in Latin letters.
_TRANSLITERATION = str.maketrans(
    {
        "а": "a", "б": "b", "в": "v", "г": "h", "ґ": "g", "д": "d", "е": "e", "є": "ie",
        "ж": "zh", "з": "z", "и": "y", "і": "i", "ї": "i", "й": "i", "к": "k", "л": "l",
        "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
        "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch", "ь": "",
        "ю": "iu", "я": "ia", "ё": "e", "ы": "y", "э": "e", "ъ": "",
    }
)  # fmt: skip


def resolve_cap_colors(
    header: ProtocolHeader,
    rosters: ProtocolRosterSummaries,
    snapshot: MatchStudioSnapshot,
    home_cap_color_hint: CapColor | None = None,
) -> ProtocolCapColorMapping:
    """Map the white and blue sides of the sheet to the home and guest teams.

    The first conclusive source wins: the explicit hint, the team names of the header, the player
    names of the rosters. Without any evidence home is assumed to be white with confidence ``0``.

    Args:
        header: Header read from the sheet.
        rosters: Roster tables read from the sheet.
        snapshot: Supplies the team names and lineups.
        home_cap_color_hint: Cap color of the home team, when the caller knows it.

    Returns:
        The mapping with its source and confidence.
    """
    if home_cap_color_hint is not None:
        return _mapping(home_cap_color_hint, "hint", _HINT_CONFIDENCE)
    return (
        _match_team_names(header, snapshot.teams)
        or _match_rosters(rosters, snapshot)
        or _mapping(WHITE, "default_home_white", _DEFAULT_CONFIDENCE)
    )


def normalize_name(text: str | None) -> str:
    """Lower-case ``text``, transliterate Cyrillic and keep space-separated alphanumeric words."""
    latin = (text or "").casefold().translate(_TRANSLITERATION)
    return " ".join("".join(char if char.isalnum() else " " for char in latin).split())


def _similarity(first: str, second: str) -> float:
    return SequenceMatcher(None, first, second, autojunk=False).ratio()


def _team_name_similarity(sheet_name: str, team_name: str) -> float:
    """Similarity of two normalized names; a full name containing the short one counts as equal."""
    sheet_words, team_words = set(sheet_name.split()), set(team_name.split())
    if not sheet_words or not team_words:
        return 0.0
    if sheet_words.issubset(team_words) or team_words.issubset(sheet_words):
        return 1.0
    return _similarity(sheet_name, team_name)


def _match_team_names(
    header: ProtocolHeader, teams: StudioTeamsSnapshot
) -> ProtocolCapColorMapping | None:
    white, blue = normalize_name(header.white_team_name), normalize_name(header.blue_team_name)
    home, guest = normalize_name(teams.home.name), normalize_name(teams.guest.name)
    home_white = _mean_similarity([(white, home), (blue, guest)])
    home_blue = _mean_similarity([(white, guest), (blue, home)])
    best = max(home_white, home_blue)
    if best < MIN_TEAM_NAME_SIMILARITY or abs(home_white - home_blue) < MIN_TEAM_NAME_MARGIN:
        return None
    return _mapping(WHITE if home_white > home_blue else BLUE, "team_name_match", best)


def _mean_similarity(pairs: Sequence[tuple[str, str]]) -> float:
    """Mean similarity of the pairs whose names are both known; ``0`` when there is none."""
    scores = [_team_name_similarity(sheet, team) for sheet, team in pairs if sheet and team]
    return sum(scores) / len(scores) if scores else 0.0


def _match_rosters(
    rosters: ProtocolRosterSummaries, snapshot: MatchStudioSnapshot
) -> ProtocolCapColorMapping | None:
    white, blue = rosters.white.players, rosters.blue.players
    home, guest = snapshot.home_lineup, snapshot.guest_lineup
    home_white = _count_matches(white, home) + _count_matches(blue, guest)
    home_blue = _count_matches(white, guest) + _count_matches(blue, home)
    best, other = max(home_white, home_blue), min(home_white, home_blue)
    if best < MIN_ROSTER_MATCHES or best < other * MIN_ROSTER_DOMINANCE:
        return None
    return _mapping(
        WHITE if home_white > home_blue else BLUE, "roster_name_match", best / (best + other)
    )


def _count_matches(players: Iterable[ProtocolRosterEntry], lineup: Iterable[LineupEntry]) -> int:
    """Distinct caps whose number and last name both match a lineup entry.

    A cap written on several rows counts once, and only when all of its rows match: repeated rows
    are not independent evidence, and contradicting ones are no evidence at all.
    """
    last_names = {entry.number: normalize_name(entry.last_name) for entry in lineup}
    matches: dict[int, bool] = {}
    for player in players:
        cap_number = player.cap_number
        is_match = _has_last_name(
            normalize_name(player.player_name), last_names.get(cap_number, "")
        )
        matches[cap_number] = is_match and matches.get(cap_number, True)
    return sum(matches.values())


def _has_last_name(sheet_name: str, last_name: str) -> bool:
    """Return whether a word of the written name reads like ``last_name``."""
    if not last_name:
        return False
    # A compound last name is written as several words, so it is also compared as a whole.
    candidates = [*sheet_name.split(), sheet_name]
    return any(
        _similarity(candidate, last_name) >= MIN_PLAYER_NAME_SIMILARITY for candidate in candidates
    )


def _mapping(
    home_cap_color: CapColor, source: CapColorSource, confidence: float
) -> ProtocolCapColorMapping:
    return ProtocolCapColorMapping(
        home_cap_color=home_cap_color,
        guest_cap_color=opposite_color(home_cap_color),
        source=source,
        confidence=round(confidence, _CONFIDENCE_DECIMALS),
    )
