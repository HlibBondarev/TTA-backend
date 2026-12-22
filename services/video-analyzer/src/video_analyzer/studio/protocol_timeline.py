"""Pure conversion of raw protocol rows into timeline events with clean time and lineup ids."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from uuid import UUID

from video_analyzer.schemas.request import LineupEntry, MatchStudioSnapshot
from video_analyzer.studio.protocol_models import (
    ACTION_EVENT_DEFINITION_IDS,
    DISQUALIFICATION_CODES,
    GUEST,
    HOME,
    TEAM_EVENT_CODES,
    ParsedProtocolEvent,
    ProtocolActionCode,
    ProtocolCapColorMapping,
    RawProtocolEvent,
    TeamSide,
)

SECONDS_PER_MINUTE = 60

_CLOCK_PATTERN = re.compile(r"(\d{1,2}):([0-5]\d)", re.ASCII)
_RUNNING_SCORE_PATTERN = re.compile(r"(\d{1,2})\s*[-–—:]\s*(\d{1,2})", re.ASCII)

LineupIds = Mapping[tuple[TeamSide, int], UUID]
"""Lineup entry ids by ``(side, cap number)``."""


def parse_clock(text: str | None) -> int | None:
    """Parse a countdown clock ``M:SS`` into seconds; ``None`` when it is not one."""
    match = _CLOCK_PATTERN.fullmatch((text or "").strip())
    if match is None:
        return None
    return int(match.group(1)) * SECONDS_PER_MINUTE + int(match.group(2))


def parse_running_score(text: str | None) -> tuple[int, int] | None:
    """Parse a ``White-Blue`` running score; ``None`` when blank or unreadable."""
    match = _RUNNING_SCORE_PATTERN.fullmatch((text or "").strip())
    return None if match is None else (int(match.group(1)), int(match.group(2)))


def clean_time_from_clock(clock_seconds: int | None, period_duration_sec: int) -> int | None:
    """Convert a countdown clock into the period-scoped elapsed clean time.

    Matches ``NormalizedMatchTime`` of the PostgreSQL routine ``normalize_match_events_time``:
    ``0`` at the start of the period, the nominal duration at its end.

    Args:
        clock_seconds: Parsed countdown clock.
        period_duration_sec: Nominal period duration.

    Returns:
        The elapsed clean seconds, or ``None`` for an unknown or out-of-range clock.
    """
    if clock_seconds is None or not 0 <= clock_seconds <= period_duration_sec:
        return None
    return period_duration_sec - clock_seconds


def period_duration_seconds(snapshot: MatchStudioSnapshot) -> int:
    """Nominal period duration of the match in seconds."""
    return snapshot.sport_configuration.period_duration_minutes * SECONDS_PER_MINUTE


def is_same_moment(first: ParsedProtocolEvent, second: ParsedProtocolEvent) -> bool:
    """Return whether two rows carry the same period and the same clock reading."""
    return (first.period_number, first.clock_seconds) == (
        second.period_number,
        second.clock_seconds,
    )


def build_timeline(
    rows: Sequence[RawProtocolEvent],
    mapping: ProtocolCapColorMapping,
    snapshot: MatchStudioSnapshot,
) -> list[ParsedProtocolEvent]:
    """Convert raw rows into timeline events, in sheet order and without any issue attached.

    Args:
        rows: Chronological rows as read from the sheet.
        mapping: Resolved cap colors of both teams.
        snapshot: Supplies the period duration and both lineups.

    Returns:
        One event per row, with ``row_index`` equal to its position in ``rows``.
    """
    duration_sec = period_duration_seconds(snapshot)
    lineup_ids = index_lineups(snapshot)
    return [
        _build_event(index, row, mapping, duration_sec, lineup_ids)
        for index, row in enumerate(rows)
    ]


def _build_event(
    index: int,
    row: RawProtocolEvent,
    mapping: ProtocolCapColorMapping,
    duration_sec: int,
    lineup_ids: LineupIds,
) -> ParsedProtocolEvent:
    code = ProtocolActionCode(row.action_code)
    is_team_event = code in TEAM_EVENT_CODES
    # A team event never belongs to a player, whatever was read in its cap cell.
    cap_number = None if is_team_event else row.cap_number
    side = mapping.side_of(row.cap_color)
    clock_seconds = parse_clock(row.clock)
    white_score, blue_score = parse_running_score(row.running_score) or (None, None)
    return ParsedProtocolEvent(
        row_index=index,
        period_number=row.period_number,
        clock=row.clock,
        clock_seconds=clock_seconds,
        normalized_match_time_sec=clean_time_from_clock(clock_seconds, duration_sec),
        action_code=code,
        mapped_event_definition_id=ACTION_EVENT_DEFINITION_IDS[code],
        is_team_event=is_team_event,
        is_disqualification=code in DISQUALIFICATION_CODES,
        cap_number=cap_number,
        cap_color=row.cap_color,
        team_side=side,
        match_lineup_id=_lineup_id(lineup_ids, side, cap_number),
        running_score=row.running_score,
        white_score=white_score,
        blue_score=blue_score,
    )


def _lineup_id(lineup_ids: LineupIds, side: TeamSide | None, cap_number: int | None) -> UUID | None:
    if side is None or cap_number is None:
        return None
    return lineup_ids.get((side, cap_number))


def index_lineups(snapshot: MatchStudioSnapshot) -> LineupIds:
    """Lineup entry ids by ``(side, cap number)``; a cap worn by two entries stays unresolved."""
    return {
        **_index_lineup(HOME, snapshot.home_lineup),
        **_index_lineup(GUEST, snapshot.guest_lineup),
    }


def _index_lineup(
    side: TeamSide, lineup: Iterable[LineupEntry]
) -> dict[tuple[TeamSide, int], UUID]:
    by_number: dict[int, list[UUID]] = {}
    for entry in lineup:
        by_number.setdefault(entry.number, []).append(entry.id)
    return {(side, number): ids[0] for number, ids in by_number.items() if len(ids) == 1}
