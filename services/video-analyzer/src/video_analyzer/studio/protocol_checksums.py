"""The four deterministic checksums of a paper protocol (pure functions, no I/O)."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from types import MappingProxyType

from video_analyzer.studio.protocol_models import (
    CAP_COLORS,
    ERROR,
    WARNING,
    WHITE,
    CapColor,
    IssueSeverity,
    ParsedProtocolEvent,
    ProtocolActionCode,
    ProtocolChecksumName,
    ProtocolFoulMark,
    ProtocolIssueCode,
    ProtocolRosterEntry,
    ProtocolRosterSummaries,
    ProtocolScoreSummary,
    ProtocolTeamScoreSummary,
    ProtocolValidationIssue,
    UnplacedFoulKind,
)
from video_analyzer.studio.protocol_timeline import SECONDS_PER_MINUTE, is_same_moment

Score = tuple[int, int]
"""Running score as ``(white, blue)`` goals."""
PlayerKey = tuple[CapColor, int]
"""Cap color and cap number."""

_FIRST_PERIOD = 1
_NO_GOAL: Score = (0, 0)
_WHITE_GOAL: Score = (1, 0)
_BLUE_GOAL: Score = (0, 1)

_EXCLUSION_FOUL = "X"
_PENALTY_FOUL = "П"
_DISQUALIFICATION_FOUL = "DQ"
_UNKNOWN_FOUL = "?"
_FOUL_CLASSES = (_EXCLUSION_FOUL, _PENALTY_FOUL, _DISQUALIFICATION_FOUL, _UNKNOWN_FOUL)

_FOUL_CLASS_BY_ACTION: Mapping[str, str] = MappingProxyType(
    {
        ProtocolActionCode.EXCLUSION: _EXCLUSION_FOUL,
        ProtocolActionCode.PENALTY: _PENALTY_FOUL,
        ProtocolActionCode.EXCLUSION_WITH_SUBSTITUTION: _DISQUALIFICATION_FOUL,
        ProtocolActionCode.EXCLUSION_WITHOUT_SUBSTITUTION: _DISQUALIFICATION_FOUL,
        ProtocolActionCode.RED_CARD: _DISQUALIFICATION_FOUL,
    }
)
_FOUL_CLASS_BY_MARK: Mapping[str, str] = MappingProxyType(
    {
        ProtocolFoulMark.EXCLUSION: _EXCLUSION_FOUL,
        ProtocolFoulMark.PENALTY: _PENALTY_FOUL,
        ProtocolFoulMark.CIRCLED_EXCLUSION: _DISQUALIFICATION_FOUL,
        ProtocolFoulMark.EXCLUSION_WITH_SUBSTITUTION: _DISQUALIFICATION_FOUL,
        ProtocolFoulMark.EXCLUSION_WITHOUT_SUBSTITUTION: _DISQUALIFICATION_FOUL,
        ProtocolFoulMark.RED_CARD: _DISQUALIFICATION_FOUL,
        ProtocolFoulMark.UNKNOWN: _UNKNOWN_FOUL,
    }
)
_FOUL_KIND_BY_CLASS: Mapping[str, UnplacedFoulKind] = MappingProxyType(
    {
        _EXCLUSION_FOUL: "exclusion",
        _PENALTY_FOUL: "penalty",
        _DISQUALIFICATION_FOUL: "disqualification",
    }
)
_MIXED_FOUL_KIND: UnplacedFoulKind = "foul"


@dataclass(frozen=True, slots=True)
class ProtocolSheet:
    """Everything the checksums compare: the timeline and the tables around it."""

    events: Sequence[ParsedProtocolEvent]
    rosters: ProtocolRosterSummaries
    score_summary: ProtocolScoreSummary
    periods_count: int
    period_duration_sec: int
    max_personal_fouls: int | None = None

    @property
    def periods(self) -> range:
        """Regular period numbers of the match."""
        return range(_FIRST_PERIOD, self.periods_count + 1)

    @property
    def shootout_period(self) -> int:
        """Period number given to penalty shootout rows."""
        return self.periods_count + 1

    @property
    def has_shootout(self) -> bool:
        """Whether the result table records shootout goals."""
        return any(self.score_summary.for_color(color).shootout_goals for color in CAP_COLORS)

    @property
    def has_shootout_rows(self) -> bool:
        """Whether the timeline itself has penalty shootout rows of either team."""
        return any(event.period_number == self.shootout_period for event in self.events)

    @property
    def regular_events(self) -> list[ParsedProtocolEvent]:
        """Rows of the regular periods."""
        return [event for event in self.events if event.period_number in self.periods]

    def goal_counts(self, color: CapColor) -> Counter[int]:
        """Goals of one team per period number, counted on the timeline."""
        return Counter(
            event.period_number
            for event in self.events
            if event.action_code == ProtocolActionCode.GOAL and event.cap_color == color
        )


@dataclass(frozen=True, slots=True)
class PlayerFouls:
    """Personal fouls of one player: the timeline rows and the marks of the roster table."""

    player: PlayerKey
    events: Sequence[ParsedProtocolEvent]
    marks: Sequence[ProtocolFoulMark]
    # Several roster rows share the cap, so it is unknown whose marks these are.
    has_duplicate_rows: bool

    @property
    def timeline(self) -> Counter[str]:
        """Fouls per class on the timeline."""
        return Counter(_FOUL_CLASS_BY_ACTION[event.action_code] for event in self.events)

    @property
    def roster(self) -> Counter[str]:
        """Fouls per class on the roster."""
        return Counter(_FOUL_CLASS_BY_MARK[mark] for mark in self.marks)

    @property
    def comparison(self) -> str:
        """Readable fouls of both tables, for messages."""
        return f"timeline {_describe_fouls(self.timeline)}, roster {_describe_fouls(self.roster)}"

    @property
    def has_same_penalties(self) -> bool:
        """Whether both tables have the same penalty fouls and every roster mark is legible."""
        timeline, roster = self.timeline, self.roster
        return timeline[_PENALTY_FOUL] == roster[_PENALTY_FOUL] and not roster[_UNKNOWN_FOUL]

    def is_padded(self, max_personal_fouls: int | None) -> bool:
        """Whether the marks of a disqualified player are filled up to the foul limit.

        Secretaries mark a disqualification (``ВЗ``, ``БЗ``, ``ЧК``) by crossing out the boxes
        that are still free, so two fouls may appear as ``X X X``.
        """
        return (
            max_personal_fouls is not None
            and len(self.events) < max_personal_fouls
            and len(self.marks) == max_personal_fouls
            and any(event.is_disqualification for event in self.events)
        )


@dataclass(frozen=True, slots=True)
class FoulSurplus:
    """Roster foul marks of one player that no timeline row accounts for."""

    player: PlayerKey
    kind: UnplacedFoulKind
    count: int
    comparison: str


def format_clock(clock_seconds: int) -> str:
    """Format seconds as a countdown clock ``M:SS``."""
    minutes, seconds = divmod(clock_seconds, SECONDS_PER_MINUTE)
    return f"{minutes}:{seconds:02d}"


def _row_issue(
    event: ParsedProtocolEvent,
    code: ProtocolIssueCode,
    checksum: ProtocolChecksumName,
    message: str,
    severity: IssueSeverity = ERROR,
) -> ProtocolValidationIssue:
    """Issue about a single row, located by its period, cap color and cap number."""
    return ProtocolValidationIssue(
        code=code,
        severity=severity,
        message=message,
        checksum=checksum,
        row_indexes=[event.row_index],
        period_number=event.period_number,
        cap_color=event.cap_color,
        cap_number=event.cap_number,
    )


# --------------------------------------------------------------------- 1. clock_monotonic


def check_clock_monotonic(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Check that clocks parse, stay in range and never increase within a period.

    Equal clocks are allowed (``П`` + ``Г``/``НР``, double ``ВЗ``). In a period whose clocks are out
    of order the smallest set of rows that breaks the order is flagged, so a single misread clock
    is reported on its own row whether it was read too high or too low.
    """
    issues = _period_sequence_issues(sheet)
    for period in sheet.periods:
        rows = [event for event in sheet.events if event.period_number == period]
        issues += _clock_value_issues(rows, sheet.period_duration_sec)
        issues += _clock_order_issues(rows)
    return issues


def _period_sequence_issues(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Rows whose period does not exist, or that go back to an earlier period."""
    last_period = sheet.shootout_period if sheet.has_shootout else sheet.periods_count
    problems = {
        event.row_index: (event, f"period {event.period_number} is not a period of this match")
        for event in sheet.events
        if not _FIRST_PERIOD <= event.period_number <= last_period
    }
    for previous, current in pairwise(sheet.events):
        if current.period_number < previous.period_number:
            reason = f"period {current.period_number} follows period {previous.period_number}"
            problems.setdefault(current.row_index, (current, reason))
    return [
        _row_issue(
            event,
            ProtocolIssueCode.PERIOD_SEQUENCE_INVALID,
            ProtocolChecksumName.CLOCK_MONOTONIC,
            f"Row {row_index}: {reason}.",
        )
        for row_index, (event, reason) in sorted(problems.items())
    ]


def _clock_value_issues(
    rows: Iterable[ParsedProtocolEvent], duration_sec: int
) -> list[ProtocolValidationIssue]:
    issues: list[ProtocolValidationIssue] = []
    for event in rows:
        if event.clock_seconds is None:
            code = ProtocolIssueCode.CLOCK_PARSE_ERROR
            message = f"clock {event.clock!r} is not a readable M:SS time."
        elif event.normalized_match_time_sec is None:
            code = ProtocolIssueCode.CLOCK_OUT_OF_RANGE
            message = f"clock {event.clock} is outside 0:00-{format_clock(duration_sec)}."
        else:
            continue
        issues.append(
            _row_issue(
                event,
                code,
                ProtocolChecksumName.CLOCK_MONOTONIC,
                f"Row {event.row_index}: {message}",
            )
        )
    return issues


def _clock_order_issues(rows: Iterable[ParsedProtocolEvent]) -> list[ProtocolValidationIssue]:
    """Flag the rows that must be wrong for the remaining clocks to be non-increasing."""
    readable = [event for event in rows if event.normalized_match_time_sec is not None]
    clocks = [event.clock_seconds or 0 for event in readable]
    kept = _longest_non_increasing(clocks)
    return [
        _row_issue(
            event,
            ProtocolIssueCode.CLOCK_NON_MONOTONIC,
            ProtocolChecksumName.CLOCK_MONOTONIC,
            f"Row {event.row_index}: clock {event.clock} breaks the countdown of period "
            f"{event.period_number} ({_neighbour_clocks(clocks, position)}).",
        )
        for position, event in enumerate(readable)
        if position not in kept
    ]


def _longest_non_increasing(values: Sequence[int]) -> set[int]:
    """Positions of the longest non-increasing subsequence.

    Among several longest ones the one that keeps the earliest positions wins, so for a plain
    pair such as ``6:43 -> 6:55`` the later value is the one left out.
    """
    lengths = [1] * len(values)
    for position in reversed(range(len(values))):
        followers = [
            lengths[later]
            for later in range(position + 1, len(values))
            if values[later] <= values[position]
        ]
        lengths[position] += max(followers, default=0)
    kept: set[int] = set()
    remaining = max(lengths, default=0)
    ceiling = max(values, default=0)
    for position, value in enumerate(values):
        if lengths[position] == remaining and value <= ceiling:
            kept.add(position)
            remaining -= 1
            ceiling = value
    return kept


def _neighbour_clocks(clocks: Sequence[int], position: int) -> str:
    before = format_clock(clocks[position - 1]) if position > 0 else "none"
    after = format_clock(clocks[position + 1]) if position + 1 < len(clocks) else "none"
    return f"previous {before}, next {after}"


# --------------------------------------------------------------------- 2. running_score_continuity


def check_running_score_continuity(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Check the running score row by row and against the result and roster total tables."""
    issues = _running_score_issues(sheet.regular_events)
    for color in CAP_COLORS:
        goals = sheet.goal_counts(color)
        summary = sheet.score_summary.for_color(color)
        issues += _period_score_issues(sheet, color, summary, goals)
        issues += _final_score_issues(sheet, color, summary, goals)
        issues += _incomplete_summary_issues(sheet, color, summary)
        issues += _roster_total_issues(sheet, color, goals)
    return issues


def _running_score_issues(events: Iterable[ParsedProtocolEvent]) -> list[ProtocolValidationIssue]:
    """Follow the score from ``0-0``.

    After a mismatch the next row may continue either from the counted or from the written score,
    so one misread score or one missing goal row is reported once and does not cascade.
    """
    issues: list[ProtocolValidationIssue] = []
    bases: tuple[Score, ...] = (_NO_GOAL,)
    for event in events:
        candidates = _next_scores(event, bases)
        written = _written_score(event)
        issue = _running_score_issue(event, candidates, written)
        if issue is not None:
            issues.append(issue)
        bases = _continue_from(candidates, written)
    return issues


def _next_scores(event: ParsedProtocolEvent, bases: Iterable[Score]) -> tuple[Score, ...]:
    """Scores that may follow ``event``; a goal of unknown color may belong to either team."""
    increments = _score_increments(event)
    return tuple(
        dict.fromkeys(
            (white + white_goal, blue + blue_goal)
            for white, blue in bases
            for white_goal, blue_goal in increments
        )
    )


def _score_increments(event: ParsedProtocolEvent) -> list[Score]:
    if event.action_code != ProtocolActionCode.GOAL:
        return [_NO_GOAL]
    if event.cap_color is None:
        return [_WHITE_GOAL, _BLUE_GOAL]
    return [_WHITE_GOAL if event.cap_color == WHITE else _BLUE_GOAL]


def _written_score(event: ParsedProtocolEvent) -> Score | None:
    if event.white_score is None or event.blue_score is None:
        return None
    return (event.white_score, event.blue_score)


def _continue_from(candidates: tuple[Score, ...], written: Score | None) -> tuple[Score, ...]:
    if written is None:
        return candidates
    if written in candidates:
        return (written,)
    return (*candidates, written)


def _running_score_issue(
    event: ParsedProtocolEvent, candidates: Sequence[Score], written: Score | None
) -> ProtocolValidationIssue | None:
    if written is None:
        return _missing_score_issue(event)
    if written in candidates:
        return None
    expected = " or ".join(f"{white}-{blue}" for white, blue in candidates)
    return _row_issue(
        event,
        ProtocolIssueCode.RUNNING_SCORE_MISMATCH,
        ProtocolChecksumName.RUNNING_SCORE_CONTINUITY,
        f"Row {event.row_index}: running score {written[0]}-{written[1]} does not continue the "
        f"timeline (expected {expected}).",
    )


def _missing_score_issue(event: ParsedProtocolEvent) -> ProtocolValidationIssue | None:
    """A goal needs a score; on any other row only an unreadable (not a blank) one is reported."""
    is_goal = event.action_code == ProtocolActionCode.GOAL
    text = (event.running_score or "").strip()
    if not is_goal and not text:
        return None
    detail = f"running score {text!r} is unreadable" if text else "goal without a running score"
    return _row_issue(
        event,
        ProtocolIssueCode.MISSING_RUNNING_SCORE,
        ProtocolChecksumName.RUNNING_SCORE_CONTINUITY,
        f"Row {event.row_index}: {detail}.",
        ERROR if is_goal else WARNING,
    )


def _summary_issue(
    code: ProtocolIssueCode,
    color: CapColor,
    message: str,
    *,
    period: int | None = None,
    severity: IssueSeverity = ERROR,
) -> ProtocolValidationIssue:
    """Issue about a cell of the result or roster total tables; no timeline row is at fault."""
    return ProtocolValidationIssue(
        code=code,
        severity=severity,
        message=message,
        checksum=ProtocolChecksumName.RUNNING_SCORE_CONTINUITY,
        period_number=period,
        cap_color=color,
    )


def _period_values(values: Sequence[int | None], periods: range) -> list[tuple[int, int | None]]:
    """Pair every regular period with its cell; cells the model left out count as unreadable."""
    padded = [*values, *([None] * len(periods))]
    return list(zip(periods, padded, strict=False))


def _period_score_issues(
    sheet: ProtocolSheet,
    color: CapColor,
    summary: ProtocolTeamScoreSummary,
    goals: Counter[int],
) -> list[ProtocolValidationIssue]:
    expected = _period_values(summary.goals_by_period, sheet.periods)
    # Without shootout rows the table is the only record of the shootout. With them both teams are
    # compared, because a team without a goal row may be the one with the missing goal.
    if sheet.has_shootout_rows:
        expected.append((sheet.shootout_period, summary.shootout_goals or 0))
    return [
        _summary_issue(
            ProtocolIssueCode.PERIOD_SCORE_MISMATCH,
            color,
            f"Period {period}: the timeline has {goals[period]} {color} goal(s), the result "
            f"table says {written}.",
            period=period,
        )
        for period, written in expected
        if written is not None and written != goals[period]
    ]


def _final_score_issues(
    sheet: ProtocolSheet,
    color: CapColor,
    summary: ProtocolTeamScoreSummary,
    goals: Counter[int],
) -> list[ProtocolValidationIssue]:
    """Compare the total; secretaries write it with or without the shootout goals."""
    regular = sum(goals[period] for period in sheet.periods)
    accepted = {regular, regular + (summary.shootout_goals or 0)}
    if summary.total_goals is None or summary.total_goals in accepted:
        return []
    return [
        _summary_issue(
            ProtocolIssueCode.FINAL_SCORE_MISMATCH,
            color,
            f"The timeline has {max(accepted)} {color} goal(s) in total, the result table says "
            f"{summary.total_goals}.",
        )
    ]


def _incomplete_summary_issues(
    sheet: ProtocolSheet, color: CapColor, summary: ProtocolTeamScoreSummary
) -> list[ProtocolValidationIssue]:
    """Say so when the result table cannot confirm the timeline, instead of passing silently."""
    cells = _period_values(summary.goals_by_period, sheet.periods)
    missing = [f"period {period}" for period, written in cells if written is None]
    if summary.total_goals is None:
        missing.append("total")
    if not missing:
        return []
    return [
        _summary_issue(
            ProtocolIssueCode.SCORE_SUMMARY_INCOMPLETE,
            color,
            f"The result table has no readable {color} goals for: {', '.join(missing)}.",
            severity=WARNING,
        )
    ]


def _roster_total_issues(
    sheet: ProtocolSheet, color: CapColor, goals: Counter[int]
) -> list[ProtocolValidationIssue]:
    totals = _period_values(sheet.rosters.for_color(color).total_goals_by_period, sheet.periods)
    return [
        _summary_issue(
            ProtocolIssueCode.ROSTER_TOTAL_MISMATCH,
            color,
            f"Period {period}: the timeline has {goals[period]} {color} goal(s), the roster "
            f"total says {written}.",
            period=period,
            severity=WARNING,
        )
        for period, written in totals
        if written is not None and written != goals[period]
    ]


def _duplicate_caps(players: Iterable[ProtocolRosterEntry]) -> set[int]:
    """Cap numbers written on more than one roster row; it is unknown which row is right."""
    counts = Counter(player.cap_number for player in players)
    return {cap_number for cap_number, count in counts.items() if count > 1}


# --------------------------------------------------------------------- 3. player_goal_tallies


def check_player_goal_tallies(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Compare every player's goals per period with the tally marks of the roster table.

    A cap with several roster rows is reported instead of being compared with one of them.
    """
    issues: list[ProtocolValidationIssue] = []
    for color in CAP_COLORS:
        scored = _goal_rows(sheet, color)
        tallies = _goal_tallies(sheet, color)
        duplicates = _duplicate_caps(sheet.rosters.for_color(color).players)
        issues += [_duplicate_tally_issue((color, cap), scored) for cap in sorted(duplicates)]
        cells = (cell for cell in scored.keys() | tallies.keys() if cell[0] not in duplicates)
        for cap_number, period in sorted(cells):
            rows = scored.get((cap_number, period), [])
            # A player without a roster row, or a cell the model left out, has no tally marks.
            tally = tallies.get((cap_number, period), 0)
            if tally != len(rows):
                issues.append(_tally_issue((color, cap_number), period, rows, tally))
    return issues


def _goal_rows(sheet: ProtocolSheet, color: CapColor) -> dict[tuple[int, int], list[int]]:
    """Row indexes of a team's goals by ``(cap number, period)``."""
    rows: dict[tuple[int, int], list[int]] = defaultdict(list)
    for event in sheet.regular_events:
        is_team_goal = event.action_code == ProtocolActionCode.GOAL and event.cap_color == color
        if is_team_goal and event.cap_number is not None:
            rows[event.cap_number, event.period_number].append(event.row_index)
    return rows


def _goal_tallies(sheet: ProtocolSheet, color: CapColor) -> dict[tuple[int, int], int | None]:
    """Tally marks by ``(cap number, period)``; ``None`` marks an illegible cell."""
    return {
        (player.cap_number, period): marks
        for player in sheet.rosters.for_color(color).players
        for period, marks in zip(sheet.periods, player.goals_by_period, strict=False)
    }


def _duplicate_tally_issue(
    player: PlayerKey, scored: Mapping[tuple[int, int], list[int]]
) -> ProtocolValidationIssue:
    color, cap_number = player
    return ProtocolValidationIssue(
        code=ProtocolIssueCode.DUPLICATE_ROSTER_CAP,
        message=(
            f"{color.capitalize()} #{cap_number}: the roster has several rows with this cap, so "
            "its goal tallies cannot be checked."
        ),
        checksum=ProtocolChecksumName.PLAYER_GOAL_TALLIES,
        row_indexes=[row for (cap, _), rows in scored.items() if cap == cap_number for row in rows],
        cap_color=color,
        cap_number=cap_number,
    )


def _tally_issue(
    player: PlayerKey, period: int, rows: list[int], tally: int | None
) -> ProtocolValidationIssue:
    color, cap_number = player
    written = "is unreadable" if tally is None else f"has {tally} mark(s)"
    return ProtocolValidationIssue(
        code=ProtocolIssueCode.PLAYER_GOAL_TALLY_MISMATCH,
        severity=WARNING if tally is None else ERROR,
        message=(
            f"{color.capitalize()} #{cap_number}, period {period}: the timeline has {len(rows)} "
            f"goal(s), the roster tally {written}."
        ),
        checksum=ProtocolChecksumName.PLAYER_GOAL_TALLIES,
        row_indexes=rows,
        period_number=period,
        cap_color=color,
        cap_number=cap_number,
    )


# --------------------------------------------------------------------- 4. player_foul_counts


def check_player_foul_counts(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Compare every player's fouls with the roster marks and check the disqualification rules.

    A cap with several roster rows is reported instead of being compared with one of them.
    """
    issues: list[ProtocolValidationIssue] = []
    for fouls in _player_fouls(sheet):
        if fouls.has_duplicate_rows:
            issues.append(_duplicate_marks_issue(fouls.player, fouls.events))
        else:
            issues += _foul_mark_issues(sheet, fouls)
        issues += _max_foul_issues(sheet, fouls.player, fouls.events)
    return [*issues, *_post_disqualification_issues(sheet)]


def find_foul_surpluses(sheet: ProtocolSheet) -> list[FoulSurplus]:
    """Find players with more foul marks on the roster than foul rows on the timeline.

    A cap with several roster rows is left out, and so is the accepted ``X X X`` padding of a
    disqualified player.

    Args:
        sheet: Timeline and tables of the protocol.

    Returns:
        One surplus per player, white caps first, in cap order.
    """
    limit = sheet.max_personal_fouls
    return [
        FoulSurplus(
            player=fouls.player,
            kind=_surplus_kind(fouls),
            count=len(fouls.marks) - len(fouls.events),
            comparison=fouls.comparison,
        )
        for fouls in _player_fouls(sheet)
        if len(fouls.marks) > len(fouls.events)
        and not fouls.has_duplicate_rows
        and not (fouls.is_padded(limit) and fouls.has_same_penalties)
    ]


def _surplus_kind(fouls: PlayerFouls) -> UnplacedFoulKind:
    """Kind shared by all marks left after the timeline rows took the marks of their own class."""
    surplus = list(fouls.roster - fouls.timeline)
    if len(surplus) != 1:
        return _MIXED_FOUL_KIND
    return _FOUL_KIND_BY_CLASS.get(surplus[0], _MIXED_FOUL_KIND)


def _player_fouls(sheet: ProtocolSheet) -> Iterator[PlayerFouls]:
    """Every player with a foul on the timeline or the roster, and every duplicate cap."""
    for color in CAP_COLORS:
        events = _foul_events(sheet, color)
        players = sheet.rosters.for_color(color).players
        marks = _foul_marks(players)
        duplicates = _duplicate_caps(players)
        for cap_number in sorted(events.keys() | marks.keys() | duplicates):
            yield PlayerFouls(
                player=(color, cap_number),
                events=events.get(cap_number, []),
                marks=marks.get(cap_number, []),
                has_duplicate_rows=cap_number in duplicates,
            )


def _foul_events(sheet: ProtocolSheet, color: CapColor) -> dict[int, list[ParsedProtocolEvent]]:
    fouls: dict[int, list[ParsedProtocolEvent]] = defaultdict(list)
    for event in sheet.events:
        is_team_foul = event.action_code in _FOUL_CLASS_BY_ACTION and event.cap_color == color
        if is_team_foul and event.cap_number is not None:
            fouls[event.cap_number].append(event)
    return fouls


def _foul_marks(players: Iterable[ProtocolRosterEntry]) -> dict[int, list[ProtocolFoulMark]]:
    return {player.cap_number: player.foul_marks for player in players if player.foul_marks}


def _duplicate_marks_issue(
    player: PlayerKey, events: Iterable[ParsedProtocolEvent]
) -> ProtocolValidationIssue:
    message = "the roster has several rows with this cap, so its foul marks cannot be checked."
    return _foul_issue(ProtocolIssueCode.DUPLICATE_ROSTER_CAP, player, events, message)


def _foul_mark_issues(sheet: ProtocolSheet, fouls: PlayerFouls) -> list[ProtocolValidationIssue]:
    player, events = fouls.player, fouls.events
    is_padded = fouls.is_padded(sheet.max_personal_fouls)
    if len(events) != len(fouls.marks) and not is_padded:
        message = f"foul count differs ({fouls.comparison})."
        return [_foul_issue(ProtocolIssueCode.PLAYER_FOUL_COUNT_MISMATCH, player, events, message)]
    # Padding marks stand for no foul of their own, so only the penalties can be compared.
    if fouls.has_same_penalties and (is_padded or _same_disqualifications(sheet, fouls)):
        return []
    message = f"foul types differ ({fouls.comparison})."
    return [
        _foul_issue(ProtocolIssueCode.PLAYER_FOUL_TYPE_MISMATCH, player, events, message, WARNING)
    ]


def _same_disqualifications(sheet: ProtocolSheet, fouls: PlayerFouls) -> bool:
    """Compare the disqualifications of two tables with the same number of fouls.

    Secretaries also circle the last ordinary foul of a player who fouled out, so then a circled
    mark may be a plain exclusion.
    """
    limit = sheet.max_personal_fouls
    fouled_out = limit is not None and len(fouls.events) >= limit
    circled = fouls.marks.count(ProtocolFoulMark.CIRCLED_EXCLUSION) if fouled_out else 0
    marked = fouls.roster[_DISQUALIFICATION_FOUL]
    return marked - circled <= fouls.timeline[_DISQUALIFICATION_FOUL] <= marked


def _describe_fouls(counts: Counter[str]) -> str:
    parts = [f"{counts[name]} {name}" for name in _FOUL_CLASSES if counts[name]]
    return " + ".join(parts) or "none"


def _max_foul_issues(
    sheet: ProtocolSheet, player: PlayerKey, events: Sequence[ParsedProtocolEvent]
) -> list[ProtocolValidationIssue]:
    limit = sheet.max_personal_fouls
    if limit is None or len(events) <= limit:
        return []
    message = f"{len(events)} personal fouls exceed the maximum of {limit}."
    return [_foul_issue(ProtocolIssueCode.FOULS_EXCEED_MAX, player, events, message, WARNING)]


def _foul_issue(
    code: ProtocolIssueCode,
    player: PlayerKey,
    events: Iterable[ParsedProtocolEvent],
    message: str,
    severity: IssueSeverity = ERROR,
) -> ProtocolValidationIssue:
    color, cap_number = player
    return ProtocolValidationIssue(
        code=code,
        severity=severity,
        message=f"{color.capitalize()} #{cap_number}: {message}",
        checksum=ProtocolChecksumName.PLAYER_FOUL_COUNTS,
        row_indexes=[event.row_index for event in events],
        cap_color=color,
        cap_number=cap_number,
    )


def _post_disqualification_issues(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Rows of a player who had already left the match for good.

    A player leaves with a disqualification code or with the last allowed personal foul. Rows at
    the same clock belong to the same incident (for example ``ВЗ`` + ``П``) and are accepted.
    """
    issues: list[ProtocolValidationIssue] = []
    fouls: Counter[PlayerKey] = Counter()
    dismissals: dict[PlayerKey, ParsedProtocolEvent] = {}
    for event in sheet.events:
        if event.cap_color is None or event.cap_number is None:
            continue
        player = (event.cap_color, event.cap_number)
        fouls[player] += event.action_code in _FOUL_CLASS_BY_ACTION
        dismissal = dismissals.get(player)
        if dismissal is not None and not is_same_moment(dismissal, event):
            issues.append(_post_disqualification_issue(event, dismissal))
        elif event.is_disqualification or fouls[player] == sheet.max_personal_fouls:
            dismissals.setdefault(player, event)
    return issues


def _post_disqualification_issue(
    event: ParsedProtocolEvent, dismissal: ParsedProtocolEvent
) -> ProtocolValidationIssue:
    return _row_issue(
        event,
        ProtocolIssueCode.ACTION_AFTER_DISQUALIFICATION,
        ProtocolChecksumName.PLAYER_FOUL_COUNTS,
        f"Row {event.row_index}: {event.cap_color} #{event.cap_number} acts after leaving the "
        f"match in period {dismissal.period_number} at {dismissal.clock} (row "
        f"{dismissal.row_index}).",
        WARNING,
    )


ProtocolChecksum = Callable[[ProtocolSheet], list[ProtocolValidationIssue]]

CHECKSUMS: Mapping[ProtocolChecksumName, ProtocolChecksum] = MappingProxyType(
    {
        ProtocolChecksumName.CLOCK_MONOTONIC: check_clock_monotonic,
        ProtocolChecksumName.RUNNING_SCORE_CONTINUITY: check_running_score_continuity,
        ProtocolChecksumName.PLAYER_GOAL_TALLIES: check_player_goal_tallies,
        ProtocolChecksumName.PLAYER_FOUL_COUNTS: check_player_foul_counts,
    }
)
"""The four checksums in report order."""
