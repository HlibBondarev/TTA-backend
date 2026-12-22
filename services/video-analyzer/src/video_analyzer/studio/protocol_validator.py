"""Deterministic validation of an extracted paper protocol (pure functions, no network or I/O).

Resolves the cap colors and lineup entries, runs the four checksums of
:mod:`video_analyzer.studio.protocol_checksums` plus the structural checks below, and marks every
timeline row that a reviewer has to look at. Mistakes on the sheet never raise: they are reported.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise

from video_analyzer.schemas.request import LineupEntry, MatchStudioSnapshot
from video_analyzer.studio.protocol_cap_colors import resolve_cap_colors
from video_analyzer.studio.protocol_checksums import (
    CHECKSUMS,
    FoulSurplus,
    ProtocolSheet,
    find_foul_surpluses,
)
from video_analyzer.studio.protocol_models import (
    CAP_COLORS,
    ERROR,
    GUEST,
    HOME,
    WARNING,
    CapColor,
    IssueSeverity,
    ParsedProtocolEvent,
    ProtocolActionCode,
    ProtocolCapColorMapping,
    ProtocolChecksumName,
    ProtocolChecksumResult,
    ProtocolIssueCode,
    ProtocolUnplacedRosterHint,
    ProtocolValidationIssue,
    ProtocolValidationReport,
    RawProtocolExtraction,
    TeamSide,
)
from video_analyzer.studio.protocol_timeline import (
    LineupIds,
    build_timeline,
    index_lineups,
    is_same_moment,
    period_duration_seconds,
)

# A yellow card may be shown to the bench, a timeout has no player, and an unknown code is already
# an error of its own.
_CODES_WITHOUT_REQUIRED_CAP: frozenset[str] = frozenset(
    {ProtocolActionCode.TIMEOUT, ProtocolActionCode.YELLOW_CARD, ProtocolActionCode.UNKNOWN}
)
_PENALTY_OUTCOME_CODES: frozenset[str] = frozenset(
    {ProtocolActionCode.GOAL, ProtocolActionCode.UNREALIZED_PENALTY}
)
_FIRST_CAP_NUMBER = 1


@dataclass(frozen=True, slots=True)
class ValidatedProtocol:
    """Result of validating one extraction against the match snapshot."""

    cap_color_mapping: ProtocolCapColorMapping
    events: list[ParsedProtocolEvent]
    report: ProtocolValidationReport
    unplaced_roster_hints: list[ProtocolUnplacedRosterHint]


def validate_protocol(
    extraction: RawProtocolExtraction,
    snapshot: MatchStudioSnapshot,
    home_cap_color_hint: CapColor | None = None,
) -> ValidatedProtocol:
    """Map, cross-check and annotate an extracted protocol.

    Args:
        extraction: Structured reading of the sheet.
        snapshot: Dual-team match snapshot; either lineup may be empty.
        home_cap_color_hint: Cap color of the home team, when the caller knows it.

    Returns:
        The cap color mapping, the annotated timeline, the validation report and the roster fouls
        without a timeline row.
    """
    mapping = resolve_cap_colors(
        extraction.header, extraction.rosters, snapshot, home_cap_color_hint
    )
    events = _suggest_action_codes(build_timeline(extraction.events, mapping, snapshot))
    configuration = snapshot.sport_configuration
    sheet = ProtocolSheet(
        events=events,
        rosters=extraction.rosters,
        score_summary=extraction.score_summary,
        periods_count=configuration.periods_count,
        period_duration_sec=period_duration_seconds(snapshot),
        max_personal_fouls=configuration.max_personal_fouls,
    )
    issues = [
        *_mapping_issues(mapping, events),
        *_structural_issues(sheet),
        *_lineup_issues(events, snapshot),
    ]
    for check in CHECKSUMS.values():
        issues += check(sheet)
    return ValidatedProtocol(
        cap_color_mapping=mapping,
        events=_annotate_events(events, issues),
        report=_build_report(issues),
        unplaced_roster_hints=_unplaced_roster_hints(sheet, mapping, index_lineups(snapshot)),
    )


def _build_report(issues: list[ProtocolValidationIssue]) -> ProtocolValidationReport:
    error_count = _count(issues, ERROR)
    return ProtocolValidationReport(
        is_valid=error_count == 0,
        error_count=error_count,
        warning_count=_count(issues, WARNING),
        checksums=[_checksum_result(name, issues) for name in CHECKSUMS],
        issues=issues,
    )


def _checksum_result(
    name: ProtocolChecksumName, issues: Iterable[ProtocolValidationIssue]
) -> ProtocolChecksumResult:
    own = [issue for issue in issues if issue.checksum == name]
    error_count = _count(own, ERROR)
    return ProtocolChecksumResult(
        name=name,
        passed=error_count == 0,
        error_count=error_count,
        warning_count=_count(own, WARNING),
    )


def _count(issues: Iterable[ProtocolValidationIssue], severity: IssueSeverity) -> int:
    return sum(issue.severity == severity for issue in issues)


def _annotate_events(
    events: Iterable[ParsedProtocolEvent], issues: Iterable[ProtocolValidationIssue]
) -> list[ParsedProtocolEvent]:
    """Attach the distinct issue codes of every row; a row with any issue needs review."""
    # Dictionaries keep the codes unique and in report order.
    codes_by_row: dict[int, dict[ProtocolIssueCode, None]] = defaultdict(dict)
    for issue in issues:
        for row_index in issue.row_indexes:
            codes_by_row[row_index][issue.code] = None
    return [
        event.model_copy(
            update={
                "issue_codes": list(codes_by_row[event.row_index]),
                "needs_review": bool(codes_by_row[event.row_index]),
            }
        )
        for event in events
    ]


# --------------------------------------------------------------------- reviewer hints


def _suggest_action_codes(events: Sequence[ParsedProtocolEvent]) -> list[ParsedProtocolEvent]:
    """Suggest ``НР`` for unreadable codes; the code itself, its error and the review flag stay."""
    missed = {
        event.row_index
        for previous, event in pairwise(events)
        if _is_probable_missed_penalty(previous, event)
    }
    suggestion = {"suggested_action_code": ProtocolActionCode.UNREALIZED_PENALTY}
    return [
        event.model_copy(update=suggestion) if event.row_index in missed else event
        for event in events
    ]


def _is_probable_missed_penalty(previous: ParsedProtocolEvent, event: ParsedProtocolEvent) -> bool:
    """Whether an unreadable row without a score directly follows a ``П`` of the other team."""
    if not _has_unknown_code(event) or (event.running_score or "").strip():
        return False
    is_after_penalty = previous.action_code == ProtocolActionCode.PENALTY
    has_opponents = None not in (previous.cap_color, event.cap_color) and (
        previous.cap_color != event.cap_color
    )
    has_same_clock = event.clock_seconds is not None and is_same_moment(previous, event)
    return is_after_penalty and has_opponents and has_same_clock


def _unplaced_roster_hints(
    sheet: ProtocolSheet, mapping: ProtocolCapColorMapping, lineup_ids: LineupIds
) -> list[ProtocolUnplacedRosterHint]:
    """Hints for roster fouls without a timeline row.

    A misread cap number below 1 names no player to look for; its count mismatch is still reported.
    """
    return [
        _unplaced_roster_hint(surplus, mapping, lineup_ids)
        for surplus in find_foul_surpluses(sheet)
        if surplus.player[1] >= _FIRST_CAP_NUMBER
    ]


def _unplaced_roster_hint(
    surplus: FoulSurplus, mapping: ProtocolCapColorMapping, lineup_ids: LineupIds
) -> ProtocolUnplacedRosterHint:
    color, cap_number = surplus.player
    side = HOME if color == mapping.home_cap_color else GUEST
    return ProtocolUnplacedRosterHint(
        team_side=side,
        cap_color=color,
        cap_number=cap_number,
        match_lineup_id=lineup_ids.get((side, cap_number)),
        kind=surplus.kind,
        count=surplus.count,
        reason=(
            f"{color.capitalize()} #{cap_number}: {surplus.count} foul mark(s) of the roster have "
            f"no timeline row ({surplus.comparison})."
        ),
    )


def _mapping_issues(
    mapping: ProtocolCapColorMapping, events: Iterable[ParsedProtocolEvent]
) -> list[ProtocolValidationIssue]:
    """Warn about an assumed mapping on every row whose team was derived from it."""
    if mapping.source != "default_home_white":
        return []
    return [
        ProtocolValidationIssue(
            code=ProtocolIssueCode.CAP_COLOR_MAPPING_UNCERTAIN,
            severity=WARNING,
            message=(
                "Neither the team names nor the rosters identify the teams; assumed that the home "
                "team wears white caps. Pass homeCapColorHint to confirm."
            ),
            row_indexes=[event.row_index for event in events if event.cap_color is not None],
        )
    ]


# --------------------------------------------------------------------- structural checks


def _structural_issues(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    if not sheet.events:
        return [
            ProtocolValidationIssue(
                code=ProtocolIssueCode.NO_PROTOCOL_EVENTS,
                message="No chronological protocol row was found on the image.",
            )
        ]
    return [
        *_flag_rows(
            sheet.events,
            _has_unknown_code,
            ProtocolIssueCode.UNKNOWN_ACTION_CODE,
            "the action code is blank or unreadable",
        ),
        *_flag_rows(
            sheet.events,
            _lacks_color,
            ProtocolIssueCode.CAP_COLOR_MISSING,
            "the cap color is blank or unreadable, so the team is unknown",
        ),
        *_flag_rows(
            sheet.events,
            _lacks_cap_number,
            ProtocolIssueCode.CAP_NUMBER_MISSING,
            "the cap number is blank or unreadable",
        ),
        # A shootout attempt is no penalty foul: its НР has no П row before it.
        *_penalty_issues(sheet.regular_events),
        *_timeout_issues(sheet),
    ]


def _has_unknown_code(event: ParsedProtocolEvent) -> bool:
    return event.action_code == ProtocolActionCode.UNKNOWN


def _lacks_color(event: ParsedProtocolEvent) -> bool:
    return event.cap_color is None and not _has_unknown_code(event)


def _lacks_cap_number(event: ParsedProtocolEvent) -> bool:
    return event.cap_number is None and event.action_code not in _CODES_WITHOUT_REQUIRED_CAP


def _flag_rows(
    events: Iterable[ParsedProtocolEvent],
    is_flagged: Callable[[ParsedProtocolEvent], bool],
    code: ProtocolIssueCode,
    reason: str,
    severity: IssueSeverity = ERROR,
) -> list[ProtocolValidationIssue]:
    """One issue per row accepted by ``is_flagged``."""
    return [
        ProtocolValidationIssue(
            code=code,
            severity=severity,
            message=f"Row {event.row_index}: {reason}.",
            row_indexes=[event.row_index],
            period_number=event.period_number,
            cap_color=event.cap_color,
            cap_number=event.cap_number,
        )
        for event in events
        if is_flagged(event)
    ]


def _penalty_issues(events: Sequence[ParsedProtocolEvent]) -> list[ProtocolValidationIssue]:
    """Every ``П`` needs a ``Г`` or ``НР`` of the other team at the same clock, and vice versa."""
    outcomes: set[int] = set()
    unresolved: set[int] = set()
    for position, event in enumerate(events):
        if event.action_code != ProtocolActionCode.PENALTY:
            continue
        outcome = _find_penalty_outcome(event, events[position + 1 :], outcomes)
        if outcome is None:
            unresolved.add(event.row_index)
        else:
            outcomes.add(outcome)

    def is_orphan(event: ParsedProtocolEvent) -> bool:
        is_unrealized = event.action_code == ProtocolActionCode.UNREALIZED_PENALTY
        return is_unrealized and event.row_index not in outcomes

    return [
        *_flag_rows(
            events,
            lambda event: event.row_index in unresolved,
            ProtocolIssueCode.PENALTY_WITHOUT_OUTCOME,
            "the penalty has no Г or НР row of the other team at the same clock",
            WARNING,
        ),
        *_flag_rows(
            events,
            is_orphan,
            ProtocolIssueCode.ORPHAN_UNREALIZED_PENALTY,
            "НР does not follow a П row of the other team at the same clock",
            WARNING,
        ),
    ]


def _find_penalty_outcome(
    penalty: ParsedProtocolEvent, followers: Iterable[ParsedProtocolEvent], used: set[int]
) -> int | None:
    """Row index of the first unused outcome of ``penalty`` among the rows of the same moment."""
    for event in followers:
        if not is_same_moment(penalty, event):
            return None
        is_outcome = event.action_code in _PENALTY_OUTCOME_CODES and event.row_index not in used
        if is_outcome and _may_be_opponents(penalty, event):
            return event.row_index
    return None


def _may_be_opponents(first: ParsedProtocolEvent, second: ParsedProtocolEvent) -> bool:
    """Whether two rows belong to different teams; an unreadable color gets the benefit."""
    return None in (first.cap_color, second.cap_color) or first.cap_color != second.cap_color


def _timeout_issues(sheet: ProtocolSheet) -> list[ProtocolValidationIssue]:
    """Compare the ``ТА`` rows of each team with the marked ``ТАЙМ-АУТ`` boxes."""
    issues: list[ProtocolValidationIssue] = []
    for color in CAP_COLORS:
        rows = [
            event
            for event in sheet.events
            if event.action_code == ProtocolActionCode.TIMEOUT and event.cap_color == color
        ]
        called = sorted(event.period_number for event in rows)
        marked = sorted(sheet.score_summary.for_color(color).timeout_periods)
        if called == marked:
            continue
        issues.append(
            ProtocolValidationIssue(
                code=ProtocolIssueCode.TIMEOUT_COUNT_MISMATCH,
                severity=WARNING,
                message=(
                    f"{color.capitalize()} timeouts differ: periods {_describe_periods(called)} "
                    f"on the timeline, {_describe_periods(marked)} in the timeout boxes."
                ),
                row_indexes=[event.row_index for event in rows],
                cap_color=color,
            )
        )
    return issues


def _describe_periods(periods: Sequence[int]) -> str:
    return ", ".join(str(period) for period in periods) or "none"


# --------------------------------------------------------------------- lineup attribution


def _lineup_issues(
    events: Sequence[ParsedProtocolEvent], snapshot: MatchStudioSnapshot
) -> list[ProtocolValidationIssue]:
    """Report caps without a lineup entry.

    With an empty lineup (single-team mode) the whole team shares one warning; with a lineup every
    unmatched row is an error of its own.
    """
    lineups: tuple[tuple[TeamSide, list[LineupEntry]], ...] = (
        (HOME, snapshot.home_lineup),
        (GUEST, snapshot.guest_lineup),
    )
    issues: list[ProtocolValidationIssue] = []
    for side, lineup in lineups:
        unmatched = [event for event in events if _is_unmatched(event, side)]
        if lineup:
            issues += _flag_rows(
                unmatched,
                lambda _: True,
                ProtocolIssueCode.CAP_NOT_IN_LINEUP,
                f"the cap does not match exactly one entry of the {side} lineup",
            )
        elif unmatched:
            issues.append(_empty_lineup_issue(side, unmatched))
    return issues


def _is_unmatched(event: ParsedProtocolEvent, side: TeamSide) -> bool:
    return (
        event.team_side == side and event.cap_number is not None and event.match_lineup_id is None
    )


def _empty_lineup_issue(
    side: TeamSide, events: Sequence[ParsedProtocolEvent]
) -> ProtocolValidationIssue:
    return ProtocolValidationIssue(
        code=ProtocolIssueCode.CAP_NOT_IN_LINEUP,
        severity=WARNING,
        message=(
            f"The snapshot has no {side} lineup; {len(events)} {side} row(s) have no lineup entry."
        ),
        row_indexes=[event.row_index for event in events],
        cap_color=events[0].cap_color,
    )
