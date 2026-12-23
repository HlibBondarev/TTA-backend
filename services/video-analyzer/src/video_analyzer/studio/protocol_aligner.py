"""Places the rows of a confirmed paper protocol on the review video.

The protocol tells what happened, who did it and at which clean time; the video tells when it can
be watched. Every row that both know is matched, in the order of the match. The time of the other
rows follows from the play time between the matched ones. Goals and fouls that only the video
"saw" are dropped, together with the stoppages that such goals left behind (#236).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import GoalStoppageRules, SportProfile, StoppageReason
from video_analyzer.studio.aligned_match import (
    AlignedMatch,
    PlacedRow,
    Placement,
    credited_color,
    shown_color,
)
from video_analyzer.studio.beacon_matching import Sighting, match_in_order, match_same_moments
from video_analyzer.studio.draft_models import StudioReviewReason
from video_analyzer.studio.goal_orientation import check_orientation
from video_analyzer.studio.match_clock import MatchPeriods, PeriodClock, PeriodSpan, period_clocks
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.period_pace import COST_SCALE, Knot, PeriodPace
from video_analyzer.studio.physical_actions import GOAL_ACTIONS, PhysicalAction, PhysicalEvent
from video_analyzer.studio.physical_timeline import is_inferred
from video_analyzer.studio.protocol_models import (
    CapColor,
    ParsedProtocolEvent,
    ProtocolActionCode,
    ProtocolParseResponse,
    ProtocolUnplacedRosterHint,
    UnplacedFoulKind,
)
from video_analyzer.verifier.goal_stoppage import paired_stoppage_ends

Code = ProtocolActionCode
Action = PhysicalAction

# How well an action fits a row of the same team; anything else does not fit at all.
_ACTION_WEIGHTS: Mapping[str, Mapping[PhysicalAction, float]] = MappingProxyType(
    {
        Code.GOAL: {Action.GOAL: 1.0, Action.OWN_GOAL: 0.8},
        Code.EXCLUSION: {Action.EXCLUSION: 1.0},
        Code.EXCLUSION_WITH_SUBSTITUTION: {Action.RED_CARD: 1.0, Action.EXCLUSION: 0.8},
        Code.EXCLUSION_WITHOUT_SUBSTITUTION: {Action.RED_CARD: 1.0, Action.EXCLUSION: 0.8},
        Code.RED_CARD: {Action.RED_CARD: 1.0, Action.EXCLUSION: 0.8},
        Code.PENALTY: {Action.PENALTY_FOUL: 1.0},
        # The model may take a penalty throw for an ordinary shot.
        Code.UNREALIZED_PENALTY: {
            Action.PENALTY_SAVED: 1.0,
            Action.PENALTY_MISSED: 1.0,
            Action.SHOT_SAVED: 0.4,
            Action.SHOT_POST: 0.4,
            Action.SHOT_MISSED: 0.4,
        },
        Code.TIMEOUT: {Action.TIMEOUT: 1.0},
    }
)
# Stoppage that a row causes, and how much its whistle alone says about the row.
_WHISTLES: Mapping[str, tuple[StoppageReason, float]] = MappingProxyType(
    {
        Code.GOAL: (StoppageReason.GOAL, 0.5),
        Code.PENALTY: (StoppageReason.PENALTY, 0.5),
        Code.TIMEOUT: (StoppageReason.TIMEOUT, 0.9),
    }
)
# The model takes some timeouts and penalties for goals, and does not know every reason.
_DOUBTFUL_REASONS = frozenset({None, StoppageReason.GOAL})
_DOUBTFUL_WHISTLE_WEIGHT = 0.4
# These events happen at the whistle; a goal happens at the ball release before it.
_WHISTLE_CODES = frozenset({Code.PENALTY, Code.TIMEOUT})
_PENALTY_OUTCOMES = frozenset({Code.GOAL, Code.UNREALIZED_PENALTY})

# How much an action fits a row if its team is not certain, or if it is the other one.
_UNCERTAIN_TEAM_WEIGHT = 0.7
_OTHER_TEAM_WEIGHT = 0.3
_WHISTLE_WINDOW_SEC = 5.0
_DEFAULT_GOAL_WINDOW = GoalStoppageRules(pre_sec=1.0, post_sec=5.0, drop_confidence=1.0)
# Usual length of a stoppage after a goal, a penalty foul or a timeout.
_UNSEEN_STOPPAGE_SEC = 45.0
# A goal after which play went on is probably a false one.
_NO_STOPPAGE_PENALTY = 0.3 * COST_SCALE
_REFINEMENT_PASSES = 2
_TIME_DECIMALS = 3

# Visual actions that the protocol would list if they were real.
_PROTOCOL_ACTIONS = frozenset(
    {
        Action.EXCLUSION,
        Action.RED_CARD,
        Action.PENALTY_FOUL,
        Action.PENALTY_SAVED,
        Action.PENALTY_MISSED,
        Action.TIMEOUT,
    }
)
_HINTED_ACTIONS: Mapping[UnplacedFoulKind, frozenset[PhysicalAction]] = MappingProxyType(
    {
        "exclusion": frozenset({Action.EXCLUSION}),
        "penalty": frozenset({Action.PENALTY_FOUL}),
        "disqualification": frozenset({Action.RED_CARD, Action.EXCLUSION}),
        "foul": frozenset({Action.EXCLUSION, Action.RED_CARD, Action.PENALTY_FOUL}),
    }
)


def align_protocol(
    protocol: ProtocolParseResponse,
    timeline: PhysicalTimeline,
    periods: MatchPeriods,
    nominal_period_sec: float,
    profile: SportProfile,
) -> AlignedMatch:
    """Place a confirmed protocol on the review video.

    Args:
        protocol: Protocol of the project.
        timeline: Everything seen in the video. Doubts are added to its events, and the goals
            of the protocol correct its orientation.
        periods: Periods that the video shows.
        nominal_period_sec: Clean duration of a period.
        profile: Supplies the window between a goal and its whistle.
    """
    rows: dict[int, list[ParsedProtocolEvent]] = defaultdict(list)
    for row in protocol.events:
        if row.mapped_event_definition_id is not None:
            rows[row.period_number].append(row)
    goal_window = profile.goal_stoppage_rules or _DEFAULT_GOAL_WINDOW
    clocks = period_clocks(timeline.anchors)

    def place_rows() -> AlignedMatch:
        match = AlignedMatch(rows=[], events=[], anchors=[])
        for number in sorted(rows.keys() | clocks.keys()):
            beacons = _beacons(rows[number], nominal_period_sec)
            span = periods.span(number)
            if span is None or number not in clocks:
                match.rows.extend(PlacedRow(beacon.row, Placement.OUTSIDE) for beacon in beacons)
                continue
            _PeriodAligner(span, beacons, timeline, nominal_period_sec, goal_window).align(match)
        return match

    warnings = _unclear_rows(protocol.events)
    warnings += check_orientation(timeline, lambda: place_rows().rows, profile)
    match = place_rows()
    match.warnings[:0] = warnings
    _keep_visual_events(match, timeline.events, protocol.unplaced_roster_hints)
    return match


def _unclear_rows(rows: Iterable[ParsedProtocolEvent]) -> list[str]:
    """Return a warning for every row that the reviewer has to check."""
    return [
        f"Protocol row {row.row_index + 1} (period {row.period_number}, clock "
        f"{row.clock or 'unreadable'}, action {row.action_code}) needs a review: "
        f"{', '.join(row.issue_codes) or 'the action is not known'}."
        for row in rows
        if row.needs_review or row.action_code == Code.UNKNOWN
    ]


# --------------------------------------------------------------------- rows of a period


@dataclass(frozen=True, slots=True)
class _Beacon:
    """A protocol row and the clean time at which it is expected."""

    row: ParsedProtocolEvent
    clean_sec: float
    # Shot from the penalty that another row of the same moment awards.
    is_penalty_throw: bool = False


def _beacons(rows: Sequence[ParsedProtocolEvent], nominal_sec: float) -> list[_Beacon]:
    """Order the rows of one period; a row without a readable clock lies between its neighbors."""
    beacons: list[_Beacon] = []
    for index, row in enumerate(rows):
        clean_sec = row.normalized_match_time_sec
        if clean_sec is None:
            before = [r.normalized_match_time_sec for r in rows[:index]]
            after = [r.normalized_match_time_sec for r in rows[index + 1 :]]
            earliest = next((t for t in reversed(before) if t is not None), 0.0)
            latest = next((t for t in after if t is not None), nominal_sec)
            clean_sec = (earliest + latest) / 2
        beacons.append(_Beacon(row, float(clean_sec), _is_penalty_throw(row, rows[:index])))
    return sorted(beacons, key=lambda beacon: (beacon.clean_sec, beacon.row.row_index))


def _is_penalty_throw(row: ParsedProtocolEvent, earlier: Iterable[ParsedProtocolEvent]) -> bool:
    return row.action_code in _PENALTY_OUTCOMES and any(
        other.action_code == Code.PENALTY
        and other.normalized_match_time_sec == row.normalized_match_time_sec
        and other.cap_color != row.cap_color
        for other in earlier
    )


class _PeriodAligner:
    """Aligns the rows of one recorded period."""

    def __init__(
        self,
        span: PeriodSpan,
        beacons: Sequence[_Beacon],
        timeline: PhysicalTimeline,
        nominal_sec: float,
        goal_window: GoalStoppageRules,
    ) -> None:
        self._span = span
        self._beacons = beacons
        self._nominal_sec = nominal_sec
        self._goal_window = goal_window
        number = span.period_number
        self._events = [e for e in timeline.events if e.candidate.period_number == number]
        self._anchors = [a for a in timeline.anchors if a.period_number == number]
        self._starts = [a for a in self._anchors if a.type == TimeAnchorType.STOPPAGE_START]
        self._seen = {a.type for a in self._anchors if not is_inferred(a)}

    def align(self, match: AlignedMatch) -> None:
        """Add the placed rows and the anchors of the period to the result."""
        sightings = [
            sighting
            for position in range(len(self._beacons))
            for sighting in self._sightings_of(position)
        ]
        matched: list[Sighting] = []
        chain: list[Sighting] = []
        pace = self._pace(self._anchors, chain)
        # A false goal stoppage hides play time, so the clock improves with every pass.
        for _ in range(_REFINEMENT_PASSES):
            chain = match_in_order(sightings, pace)
            matched = [*chain, *match_same_moments(chain, sightings)]
            anchors, ghosts = self._without_ghosts(matched)
            pace = self._pace(anchors, chain)
        match.anchors.extend(anchors)
        match.pruned_goal_stoppages += len(ghosts)
        match.warnings.extend(
            f"Removed the goal stoppage at {ghost.video_time_sec}s (period "
            f"{ghost.period_number}): the protocol has no goal there."
            for ghost in ghosts
        )
        placed = {sighting.position: self._placed(sighting) for sighting in matched}
        match.rows.extend(
            placed.get(position) or self._estimated(position, chain, pace)
            for position in range(len(self._beacons))
        )

    def _pace(
        self, anchors: Sequence[Pass1AnchorCandidate], chain: Sequence[Sighting]
    ) -> PeriodPace:
        return PeriodPace(
            self._span,
            self._clock(anchors),
            self._nominal_sec,
            sees_start=TimeAnchorType.PERIOD_START in self._seen,
            sees_end=TimeAnchorType.PERIOD_END in self._seen,
            known=[sighting.knot for sighting in chain if self._is_timed(sighting.position)],
        )

    def _clock(self, anchors: Sequence[Pass1AnchorCandidate]) -> PeriodClock:
        return period_clocks(anchors)[self._span.period_number]

    def _is_timed(self, position: int) -> bool:
        return self._beacons[position].row.normalized_match_time_sec is not None

    # ------------------------------------------------------------- what may show a row

    def _sightings_of(self, position: int) -> list[Sighting]:
        beacon = self._beacons[position]
        code = beacon.row.action_code
        weights = [(event, _weight(beacon.row, event)) for event in self._events]
        fitting = [(event, weight) for event, weight in weights if weight > 0]
        shown = [
            self._sighting(
                position,
                self._time_of(code, event),
                COST_SCALE * weight + event.candidate.confidence,
                event=event,
                whistle=self._goal_whistle(event),
            )
            for event, weight in fitting
        ]
        heard = [
            self._sighting(
                position,
                start.video_time_sec,
                COST_SCALE * weight + start.confidence,
                whistle=start,
            )
            for start, weight in ((start, _whistle_weight(code, start)) for start in self._starts)
            # The action itself is the better sighting of the two.
            if weight > 0 and not any(self._is_whistle_of(start, event) for event, _ in fitting)
        ]
        return [*shown, *heard]

    def _sighting(self, position: int, time_sec: float, score: float, **shown: object) -> Sighting:
        beacon = self._beacons[position]
        is_marked = any(
            time_sec - self._goal_window.pre_sec <= start.video_time_sec
            and start.video_time_sec <= time_sec + _WHISTLE_WINDOW_SEC
            for start in self._starts
        )
        misses_stoppage = beacon.row.action_code in _WHISTLES and not is_marked
        return Sighting(
            position=position,
            knot=Knot(beacon.clean_sec, time_sec),
            score=score - _NO_STOPPAGE_PENALTY if misses_stoppage else score,
            spare_sec=_UNSEEN_STOPPAGE_SEC if misses_stoppage else 0.0,
            **shown,
        )

    def _time_of(self, code: str, event: PhysicalEvent) -> float:
        """Return the time of the whistle for a penalty foul or a timeout."""
        if code not in _WHISTLE_CODES:
            return event.video_time_sec
        reason = _WHISTLES[code][0]
        whistles = [
            start.video_time_sec
            for start in self._starts
            if start.stoppage_reason == reason and self._is_whistle_of(start, event)
        ]
        return min(
            whistles, key=lambda t: abs(t - event.video_time_sec), default=event.video_time_sec
        )

    def _is_whistle_of(self, start: Pass1AnchorCandidate, event: PhysicalEvent) -> bool:
        return abs(start.video_time_sec - event.video_time_sec) <= _WHISTLE_WINDOW_SEC

    def _goal_whistle(self, event: PhysicalEvent) -> Pass1AnchorCandidate | None:
        """Return the start of the stoppage after a goal; ``None`` for all other actions."""
        if event.action not in GOAL_ACTIONS:
            return None
        return next((s for s in self._starts if self._is_after_goal(s, event.video_time_sec)), None)

    def _is_after_goal(self, start: Pass1AnchorCandidate, goal_sec: float) -> bool:
        delay = start.video_time_sec - goal_sec
        return -self._goal_window.pre_sec <= delay <= self._goal_window.post_sec

    # ------------------------------------------------------------- goal stoppages

    def _without_ghosts(
        self, matched: Sequence[Sighting]
    ) -> tuple[list[Pass1AnchorCandidate], list[Pass1AnchorCandidate]]:
        """Remove the goal stoppages that no row of the protocol explains.

        Returns:
            The remaining anchors, and the starts of the removed stoppages.
        """
        ends = paired_stoppage_ends(self._anchors)
        doubtful = [start for start in self._starts if start.stoppage_reason in _DOUBTFUL_REASONS]
        reasons = {id(start): self._explain(start, matched) for start in doubtful}
        false_goals = self._goals_without_row(matched)
        ghosts = [
            start
            for start in doubtful
            if reasons[id(start)] is None and self._belongs_to_goal(start, false_goals)
        ]
        removed = {id(ghost) for ghost in ghosts}
        removed |= {id(ends[id(ghost)]) for ghost in ghosts if id(ghost) in ends}
        anchors = [
            replace(anchor, stoppage_reason=reasons.get(id(anchor)) or anchor.stoppage_reason)
            for anchor in self._anchors
            if id(anchor) not in removed
        ]
        return anchors, ghosts

    def _goals_without_row(self, matched: Sequence[Sighting]) -> list[float]:
        """Return the times of the goals that the protocol does not know."""
        real = {id(sighting.event) for sighting in matched}
        return [
            event.video_time_sec
            for event in self._events
            if event.action in GOAL_ACTIONS and id(event) not in real
        ]

    def _belongs_to_goal(self, start: Pass1AnchorCandidate, goals_sec: Iterable[float]) -> bool:
        """Tell whether a stoppage was reported for a goal, or right after one of these goals."""
        return start.stoppage_reason == StoppageReason.GOAL or any(
            self._is_after_goal(start, goal_sec) for goal_sec in goals_sec
        )

    def _explain(
        self, start: Pass1AnchorCandidate, matched: Sequence[Sighting]
    ) -> StoppageReason | None:
        """Return what stopped the play; a penalty or a timeout is easily taken for a goal."""
        found: set[StoppageReason] = set()
        for sighting in matched:
            code = self._beacons[sighting.position].row.action_code
            seen_sec = sighting.knot.video_sec
            if code == Code.GOAL and self._is_after_goal(start, seen_sec):
                return StoppageReason.GOAL
            if (
                code in _WHISTLE_CODES
                and abs(start.video_time_sec - seen_sec) <= _WHISTLE_WINDOW_SEC
            ):
                found.add(_WHISTLES[code][0])
        return min(found, default=None)

    # ------------------------------------------------------------- times of the rows

    def _placed(self, sighting: Sighting) -> PlacedRow:
        row = self._beacons[sighting.position].row
        is_certain = _shows_exactly(row, sighting)
        return PlacedRow(
            row=row,
            placement=Placement.MATCHED if is_certain else Placement.INTERPOLATED,
            video_time_sec=round(sighting.knot.video_sec, _TIME_DECIMALS),
            event=sighting.event if is_certain else None,
        )

    def _estimated(self, position: int, chain: Sequence[Sighting], pace: PeriodPace) -> PlacedRow:
        """Place a row by the play time between its matched neighbors."""
        beacon = self._beacons[position]
        known = [sighting for sighting in chain if self._is_timed(sighting.position)]
        time_sec = pace.locate(
            beacon.clean_sec,
            next((s.knot for s in reversed(known) if s.position < position), None),
            next((s.knot for s in known if s.position > position), None),
            after_stoppage=beacon.is_penalty_throw,
        )
        if time_sec is None:
            return PlacedRow(beacon.row, Placement.OUTSIDE)
        return PlacedRow(beacon.row, Placement.INTERPOLATED, round(time_sec, _TIME_DECIMALS))


def _weight(row: ParsedProtocolEvent, event: PhysicalEvent) -> float:
    """Return how well an action fits a row: 0 if it cannot be the same."""
    weight = _ACTION_WEIGHTS[row.action_code].get(event.action, 0.0)
    return weight * _team_weight(row.cap_color, event)


def _team_weight(color: CapColor | None, event: PhysicalEvent) -> float:
    """Return how well the team of an action fits the one of a row.

    The model mistakes the team of some actions that it sees at the right time, so the other
    team only makes an action unlikely.
    """
    shown = shown_color(event)
    if shown is None or color is None:
        return _UNCERTAIN_TEAM_WEIGHT
    if shown != color:
        return _OTHER_TEAM_WEIGHT
    return 1.0 if credited_color(event) == color else _UNCERTAIN_TEAM_WEIGHT


def _shows_exactly(row: ParsedProtocolEvent, sighting: Sighting) -> bool:
    """Tell whether a sighting leaves no doubt about the row and its time.

    The whistle for a goal tells only roughly when the ball was released.
    """
    if sighting.event is not None:
        return row.cap_color is None or shown_color(sighting.event) in (None, row.cap_color)
    return (
        row.action_code in _WHISTLE_CODES
        and sighting.whistle.stoppage_reason == _WHISTLES[row.action_code][0]
    )


def _whistle_weight(code: str, start: Pass1AnchorCandidate) -> float:
    """Return how well the start of a stoppage alone fits a row: 0 if it cannot be the same."""
    if code not in _WHISTLES:
        return 0.0
    reason, weight = _WHISTLES[code]
    if start.stoppage_reason == reason:
        return weight
    return _DOUBTFUL_WHISTLE_WEIGHT if start.stoppage_reason in _DOUBTFUL_REASONS else 0.0


# --------------------------------------------------------------------- the rest of the video


def _keep_visual_events(
    match: AlignedMatch,
    events: Iterable[PhysicalEvent],
    hints: Sequence[ProtocolUnplacedRosterHint],
) -> None:
    """Keep what the protocol does not record, and the fouls that a roster mark explains."""
    matched = {id(row.event) for row in match.rows if row.event is not None}
    for event in events:
        if id(event) in matched:
            continue
        if event.action in GOAL_ACTIONS:
            match.dropped_false_goals += 1
            match.warnings.append(f"Dropped {event.describe()}: it is not in the protocol.")
        elif event.action not in _PROTOCOL_ACTIONS or _apply_hints(event, hints):
            match.events.append(event)
        else:
            match.dropped_events += 1
            match.warnings.append(f"Dropped {event.describe()}: it is not in the protocol.")


def _apply_hints(event: PhysicalEvent, hints: Sequence[ProtocolUnplacedRosterHint]) -> bool:
    """Tell whether a foul may be a roster mark without a row, and note whose mark it is."""
    fitting = [
        hint
        for hint in hints
        if hint.cap_color == event.acting_color and event.action in _HINTED_ACTIONS[hint.kind]
    ]
    if not fitting:
        return False
    event.candidate.needs_review = True
    event.candidate.review_reasons.append(StudioReviewReason.MATCHES_UNPLACED_ROSTER_HINT.value)
    event.hinted_lineup_ids = [
        hint.match_lineup_id for hint in fitting if hint.match_lineup_id is not None
    ]
    return True
