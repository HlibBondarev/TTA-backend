"""Decides which player each event of a draft belongs to.

The analysis and every re-attribution run the same decision over all events in the order of the
match, from nothing but the stored evidence and the current project data. So a re-attribution
needs neither the video nor the previous result.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from video_analyzer.pass1.goal_linker import Interval
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.event_attribution import AttributionInputs, resolve_attribution
from video_analyzer.pass2.failure_reasons import (
    REVIEW_ASSIST_SAME_AS_SCORER,
    REVIEW_GOALKEEPER_RECENTLY_EXCLUDED,
    REVIEW_SHOT_DIRECTION_INCONSISTENT,
)
from video_analyzer.pass2.goalkeeper_attribution import (
    AttributedExclusion,
    GoalkeeperContext,
    attribute_goalkeeper,
    event_review_reasons,
    exclusion_actor_id,
    goalkeeper_entries,
    ranked_goalkeeper_candidates,
)
from video_analyzer.pass2.lineup_matcher import (
    ActorEvidence,
    LineupMatcher,
    LineupMatchOutcome,
    flag_for_review,
)
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.schemas.draft import CandidateLineup, FoulImpact, PossessionChange
from video_analyzer.schemas.request import AnalysisOptions, LineupEntry
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import resolve_exclusion_duration_sec
from video_analyzer.studio.active_roster import ActiveRoster, MatchMoment, PlayerStatus
from video_analyzer.studio.cap_readings import read_caps
from video_analyzer.studio.draft_entry import DraftEntry, candidate_of, index_catalog
from video_analyzer.studio.draft_models import (
    SOURCE_PROTOCOL,
    OffCameraSubstitutionReason,
    OffCameraSubstitutionWarning,
    StudioEventEvidence,
    StudioReviewReason,
    VisualSubstitutionHint,
)
from video_analyzer.studio.match_clock import PeriodClock
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import GUEST, HOME, TeamSide
from video_analyzer.studio.substitution_hints import visual_substitution_hint

MAX_ACTIVE_PLAYERS = 7
"""Players of one team in the water; the reviewer can choose among all of them."""
MIN_CAP_CONFIDENCE: float = AnalysisOptions().min_cap_confidence
"""Confidence that a cap reading needs to confirm a player, as in the single-team analysis."""

_PROTOCOL_PLAYER = "Named by the protocol"
_GOALKEEPER_IN_WATER = "Goalkeeper in the water"
_PERIOD_GOALKEEPER = "Goalkeeper of the period"
_ROSTER_FOUL = "Roster foul without a protocol row"
_ROSTER_HINT_REASON = StudioReviewReason.MATCHES_UNPLACED_ROSTER_HINT.value
_CERTAIN_SCORE = 1.0
_UNLIKELY_SCORE = 0.3
_HINT_BOOST = 0.3
_HINT_SCORE = 0.5

_SUBSTITUTION_REASONS: Mapping[PlayerStatus, OffCameraSubstitutionReason] = {
    PlayerStatus.ON_BENCH: OffCameraSubstitutionReason.ON_BENCH,
    PlayerStatus.EXCLUDED: OffCameraSubstitutionReason.EXCLUDED,
    PlayerStatus.DISQUALIFIED: OffCameraSubstitutionReason.DISQUALIFIED,
}
_SUBSTITUTION_TEXTS: Mapping[PlayerStatus, str] = {
    PlayerStatus.ON_BENCH: "is on the bench by the entered presences",
    PlayerStatus.EXCLUDED: "is still excluded",
    PlayerStatus.DISQUALIFIED: "has already been disqualified",
}


@dataclass(slots=True)
class AttributionReport:
    """What the reviewer has to know besides the events themselves."""

    substitution_warnings: list[OffCameraSubstitutionWarning] = field(default_factory=list)
    # In the order of the video.
    substitution_hints: list[VisualSubstitutionHint] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    # Players in the water at every event whose player follows from the cap.
    possible_actors: dict[UUID, list[LineupEntry]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Decision:
    """The player of an event, or the candidates for it."""

    player: LineupEntry | None = None
    candidates: list[CandidateLineup] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    cap_confidence: float | None = None
    # Player who may have been excluded; that is not certain enough to change the roster.
    suspect_id: UUID | None = None


class StudioAttributor:
    """Attributes the events of one draft to the players in the water."""

    def __init__(
        self,
        project: StudioProject,
        contexts: Mapping[TeamSide, AnalysisContext],
        clocks: Mapping[int, PeriodClock],
        matcher: LineupMatcher | None = None,
    ) -> None:
        """Read the players and the rules of the match.

        Args:
            project: Supplies the lineups, presences, goalkeepers and captains.
            contexts: View of every analysed team.
            clocks: Play time of every recorded period.
            matcher: Resolves cap numbers within a lineup.
        """
        snapshot = project.studio_snapshot
        self._project = project
        self._contexts = contexts
        self._clocks = clocks
        self._matcher = matcher or LineupMatcher()
        self._players = {e.id: e for e in (*snapshot.home_lineup, *snapshot.guest_lineup)}
        self._captains = {
            HOME: project.home_captain_lineup_id,
            GUEST: project.guest_captain_lineup_id,
        }
        self._profile = next(iter(contexts.values())).profile
        self._catalog = index_catalog(next(iter(contexts.values())).event_catalog)
        self._exclusion_sec = resolve_exclusion_duration_sec(self._profile, self._catalog.values())
        self._stoppages: dict[int, Sequence[Interval]] = {
            period: clock.stoppages for period, clock in clocks.items()
        }
        self._dismissed_ids = _dismissed_players(project)
        self._roster = self._new_roster()
        self._suspected: dict[TeamSide, list[AttributedExclusion]] = {HOME: [], GUEST: []}
        self._players_of_events: dict[UUID, LineupEntry] = {}
        self._hinted_players: dict[UUID, list[UUID]] = {}

    def _new_roster(self) -> ActiveRoster:
        snapshot = self._project.studio_snapshot
        return ActiveRoster(
            {HOME: snapshot.home_lineup, GUEST: snapshot.guest_lineup},
            self._project.presences,
            self._clocks,
            self._exclusion_sec,
            snapshot.sport_configuration.max_personal_fouls,
        )

    def attribute(self, entries: Sequence[DraftEntry]) -> AttributionReport:
        """Set the player, the candidates and the review state of every event.

        Args:
            entries: All events of the draft; their events are changed in place.
        """
        self._roster = self._new_roster()
        self._suspected = {HOME: [], GUEST: []}
        self._players_of_events = {}
        self._hinted_players = {
            entry.event.id: entry.evidence.hinted_lineup_ids for entry in entries
        }
        report = AttributionReport()
        if self._roster.unknown_presences:
            report.warnings.append(
                f"Ignored {len(self._roster.unknown_presences)} presences of players who are in "
                "neither lineup."
            )
        for entry in sorted(entries, key=self._order):
            decision = self._decide(entry, report)
            _apply(entry, decision)
            hint = visual_substitution_hint(entry, self._roster, self._profile)
            if hint is not None:
                report.substitution_hints.append(hint)
            self._record(entry, decision)
        report.substitution_hints.sort(key=lambda hint: hint.video_time_sec)
        return report

    def _order(self, entry: DraftEntry) -> tuple[bool, datetime]:
        """Return the sort key of an event.

        An assist comes before its goal, but it takes the scorer to tell who assisted.
        """
        return self._is_never_the_scorers(entry), entry.event.event_timestamp

    def _is_never_the_scorers(self, entry: DraftEntry) -> bool:
        return entry.event.event_definition_id in self._profile.scorer_distinct_event_ids

    # ------------------------------------------------------------- decisions

    def _decide(self, entry: DraftEntry, report: AttributionReport) -> _Decision:
        event = entry.event
        moment = MatchMoment.of(event)
        named = self._players.get(entry.evidence.protocol_lineup_id)
        if named is not None:
            self._check_presence(entry, named, moment, report)
            return _Decision(
                player=named,
                candidates=[_candidate(named, _CERTAIN_SCORE, _PROTOCOL_PLAYER)],
                reasons=self._doubts(entry),
            )
        if event.is_team_event:
            return _Decision(
                player=self._representative(event.team_side, moment), reasons=self._doubts(entry)
            )
        if self._profile.is_goalkeeper_event(event.event_definition_id):
            return self._goalkeeper(entry, moment, report)
        return self._field_player(entry, moment, report)

    def _doubts(self, entry: DraftEntry) -> list[str]:
        return event_review_reasons(self._candidate_of(entry))

    def _candidate_of(self, entry: DraftEntry) -> Pass1EventCandidate:
        """Return an event for the single-team pipeline, without the reason of a dismissed hint.

        The stored evidence keeps that reason, so it comes back when the dismissal is undone.
        """
        candidate = candidate_of(entry, self._catalog)
        if _ROSTER_HINT_REASON in candidate.review_reasons and not self._has_open_hint(entry):
            others = [item for item in candidate.review_reasons if item != _ROSTER_HINT_REASON]
            candidate.review_reasons, candidate.needs_review = others, bool(others)
        return candidate

    def _has_open_hint(self, entry: DraftEntry) -> bool:
        """Whether a roster foul that is not dismissed may still explain a foul of the video.

        Only the event of the team that committed the foul knows the players. Without any, the
        roster foul belongs to a cap that is in neither lineup.
        """
        event = entry.event
        hinted: Sequence[UUID | None] = (
            self._hinted_players.get(event.id)
            or self._hinted_players.get(event.mirrored_event_id)
            or [None]
        )
        return any(lineup_id not in self._dismissed_ids for lineup_id in hinted)

    def _check_presence(
        self,
        entry: DraftEntry,
        player: LineupEntry,
        moment: MatchMoment,
        report: AttributionReport,
    ) -> None:
        """Report a player of the protocol who cannot have been in the water."""
        event = entry.event
        status = self._roster.status(event.team_side, player.id, moment)
        if (
            event.source != SOURCE_PROTOCOL
            or event.is_team_event
            or event.video_time_sec is None
            or status == PlayerStatus.ACTIVE
        ):
            return
        report.substitution_warnings.append(
            OffCameraSubstitutionWarning(
                event_id=event.id,
                team_side=event.team_side,
                match_lineup_id=player.id,
                cap_number=player.number,
                period_number=event.period_number,
                video_time_sec=event.video_time_sec,
                action_code=event.action_code,
                reason=_SUBSTITUTION_REASONS[status],
                message=(
                    f"The protocol records '{event.event_name}' of cap {player.number} "
                    f"({event.team_side}) at {event.video_time_sec:.1f}s, but the player "
                    f"{_SUBSTITUTION_TEXTS[status]}. The camera may have missed a substitution."
                ),
            )
        )

    # ------------------------------------------------------------- timeout

    def _representative(self, side: TeamSide, moment: MatchMoment) -> LineupEntry | None:
        """Return the player to whom TTA assigns a timeout: goalkeeper, captain, lowest cap.

        If nobody is known to be in the water, a player on the bench takes the timeout.
        """
        players = sorted(self._roster.players(side, moment), key=lambda entry: entry.number)
        may_play = [
            entry
            for entry in self._roster.eligible(side, moment)
            if self._roster.status(side, entry.id, moment) != PlayerStatus.EXCLUDED
        ]
        keepers = goalkeeper_entries(players, self._profile)
        configured = self._configured_goalkeeper(side, moment.period_number)
        preferred = [
            *(entry for entry in keepers if entry == configured),
            *keepers,
            *(entry for entry in players if entry.id == self._captains[side]),
            *players,
            *sorted(may_play, key=lambda entry: entry.number),
        ]
        return next(iter(preferred), None)

    # ------------------------------------------------------------- goalkeeper

    def _configured_goalkeeper(self, side: TeamSide, period_number: int) -> LineupEntry | None:
        goalkeepers = self._project.goalkeepers_by_period.get(str(period_number))
        if goalkeepers is None:
            return None
        return self._players.get(
            goalkeepers.home_goalkeeper_lineup_id
            if side == HOME
            else goalkeepers.guest_goalkeeper_lineup_id
        )

    def _goalkeeper(
        self, entry: DraftEntry, moment: MatchMoment, report: AttributionReport
    ) -> _Decision:
        event = entry.event
        side = event.team_side
        in_water = goalkeeper_entries(self._roster.players(side, moment), self._profile)
        configured = self._configured_goalkeeper(side, event.period_number)
        if configured is not None:
            return self._period_goalkeeper(entry, configured, in_water, moment)
        is_strict = self._profile.is_strict_goalkeeper_event(event.event_definition_id)
        if len(in_water) > 1 and not is_strict:
            # The cap may tell which goalkeeper made the mistake.
            return self._field_player(entry, moment, report)
        return self._lineup_goalkeeper(entry, moment)

    def _period_goalkeeper(
        self,
        entry: DraftEntry,
        configured: LineupEntry,
        in_water: Sequence[LineupEntry],
        moment: MatchMoment,
    ) -> _Decision:
        """Trust the goalkeeper entered for the period, unless that player was not in goal."""
        others = [keeper for keeper in in_water if keeper.id != configured.id]
        status = self._roster.status(entry.event.team_side, configured.id, moment)
        reasons = self._doubts(entry)
        if status in (PlayerStatus.EXCLUDED, PlayerStatus.DISQUALIFIED):
            reasons.append(StudioReviewReason.GOALKEEPER_EXCLUDED_OR_DQ.value)
        elif status == PlayerStatus.ON_BENCH and others:
            reasons.append(StudioReviewReason.GOALKEEPER_NOT_IN_WATER.value)
        else:
            return _Decision(
                player=configured,
                candidates=[_candidate(configured, _CERTAIN_SCORE, _PERIOD_GOALKEEPER)],
                reasons=reasons,
            )
        score = _CERTAIN_SCORE / max(1, len(others))
        return _Decision(
            player=others[0] if len(others) == 1 else None,
            candidates=[
                *(_candidate(keeper, score, _GOALKEEPER_IN_WATER) for keeper in others),
                _candidate(configured, _UNLIKELY_SCORE, _PERIOD_GOALKEEPER),
            ],
            reasons=reasons,
        )

    def _lineup_goalkeeper(self, entry: DraftEntry, moment: MatchMoment) -> _Decision:
        """Attribute the event like the single-team analysis, among the goalkeepers who may play.

        That analysis also decides what a recent exclusion of a goalkeeper means. It looks back over
        the usual duration only, so a goalkeeper who is out for longer is never confirmed here.
        """
        side = entry.event.team_side
        keepers = goalkeeper_entries(self._roster.eligible(side, moment), self._profile)
        on_duty = [
            keeper
            for keeper in keepers
            if self._roster.status(side, keeper.id, moment) != PlayerStatus.ON_BENCH
        ]
        result = attribute_goalkeeper(
            self._candidate_of(entry),
            GoalkeeperContext(
                lineup=on_duty or keepers,
                profile=self._profile,
                exclusions=self._suspected[side],
                stoppage_intervals=self._stoppages,
                exclusion_lookback_sec=self._exclusion_sec,
            ),
        )
        keeper = self._players.get(result.match_lineup_id)
        if (
            keeper is not None
            and self._roster.status(side, keeper.id, moment) == PlayerStatus.EXCLUDED
        ):
            reasons = [*result.review_reasons, REVIEW_GOALKEEPER_RECENTLY_EXCLUDED]
            return _Decision(
                candidates=ranked_goalkeeper_candidates([keeper], None),
                reasons=list(dict.fromkeys(reasons)),
            )
        return _Decision(
            player=keeper,
            candidates=result.candidate_lineup_ids,
            reasons=result.review_reasons,
        )

    # ------------------------------------------------------------- everybody else

    def _field_player(
        self, entry: DraftEntry, moment: MatchMoment, report: AttributionReport
    ) -> _Decision:
        """Resolve the player from the cap reading, among the players in the water."""
        event, evidence = entry.event, entry.evidence
        in_water = self._roster.players(event.team_side, moment)
        scorer = self._scorer_after(entry)
        players = [player for player in in_water if player != scorer]
        report.possible_actors[event.id] = players
        if not players:
            return _Decision(
                reasons=[*self._doubts(entry), StudioReviewReason.NO_ACTIVE_PLAYERS.value]
            )
        allowed = role_allowed_caps(players, event.event_definition_id, self._profile)
        outcome = resolve_attribution(
            _inputs_of(evidence, self._candidate_of(entry), read_caps(evidence, allowed)),
            self._matcher,
            _narrowed(self._contexts[event.team_side], players),
            MIN_CAP_CONFIDENCE,
            max_candidates=MAX_ACTIVE_PLAYERS,
        )
        if evidence.shot_direction_inconsistent:
            outcome = flag_for_review(outcome, REVIEW_SHOT_DIRECTION_INCONSISTENT)
        if evidence.assist_same_as_scorer or _shows(evidence, scorer, in_water):
            outcome = flag_for_review(outcome, REVIEW_ASSIST_SAME_AS_SCORER)
        hinted = [i for i in evidence.hinted_lineup_ids if i not in self._dismissed_ids]
        candidates = self._with_hints(outcome.candidate_lineup_ids, hinted)
        return _Decision(
            player=self._players.get(outcome.match_lineup_id),
            candidates=candidates,
            reasons=outcome.review_reasons,
            cap_confidence=outcome.cap_confidence,
            suspect_id=self._suspect(entry, outcome),
        )

    def _scorer_after(self, entry: DraftEntry) -> LineupEntry | None:
        """Return who scored after an assist: that player cannot have made it."""
        if not self._is_never_the_scorers(entry):
            return None
        return self._players_of_events.get(entry.event.leads_to_event_id)

    def _with_hints(
        self, candidates: Sequence[CandidateLineup], hinted: Collection[UUID]
    ) -> list[CandidateLineup]:
        """Move the players whose roster marks lack a row to the front."""
        known = {item.match_lineup_id: item for item in candidates}
        boosted = [
            _candidate(
                self._players[lineup_id],
                min(_CERTAIN_SCORE, known[lineup_id].score + _HINT_BOOST)
                if lineup_id in known
                else _HINT_SCORE,
                _ROSTER_FOUL,
            )
            for lineup_id in hinted
            if lineup_id in self._players
        ]
        others = [item for item in candidates if item.match_lineup_id not in hinted]
        return sorted([*boosted, *others], key=lambda item: -item.score)

    def _suspect(self, entry: DraftEntry, outcome: LineupMatchOutcome) -> UUID | None:
        doubts = self._doubts(entry)
        return exclusion_actor_id(
            outcome.match_lineup_id,
            [item.match_lineup_id for item in outcome.candidate_lineup_ids],
            [reason for reason in outcome.review_reasons if reason not in doubts],
        )

    # ------------------------------------------------------------- what follows from an event

    def _record(self, entry: DraftEntry, decision: _Decision) -> None:
        """Tell the roster what the event means for the players in the water."""
        event = entry.event
        moment = MatchMoment.of(event)
        definition = self._catalog[event.event_definition_id]
        self._release(definition, event.team_side, moment)
        if (
            event.event_definition_id in self._profile.goalkeeper_exclusion_event_ids
            or _is_timed_exclusion(definition)
        ):
            self._suspect_exclusion(entry, decision)
        if decision.player is not None and not event.is_team_event:
            self._players_of_events[event.id] = decision.player
            self._punish(decision.player.id, entry, moment)

    def _release(self, definition: EventDefinition, side: TeamSide, moment: MatchMoment) -> None:
        """Record what may end an exclusion: a goal or the ball for one of the teams.

        A negative event with a score, such as an own goal or a conceded goal, is a goal of the
        opponent. The database tells which events decide who has the ball. In water polo a save, a
        block and a miss do not: the attackers often keep the ball with a corner throw or a
        rebound (#282).
        """
        opponent = GUEST if side == HOME else HOME
        if definition.score > 0:
            self._roster.add_goal(side if definition.is_positive else opponent, moment)
        if definition.possession_change == PossessionChange.GAINED:
            self._roster.add_possession_change(side, moment)
        elif definition.possession_change == PossessionChange.LOST:
            self._roster.add_possession_change(opponent, moment)

    def _suspect_exclusion(self, entry: DraftEntry, decision: _Decision) -> None:
        event = entry.event
        lineup_id = decision.player.id if decision.player else decision.suspect_id
        if lineup_id is not None and event.video_time_sec is not None:
            self._suspected[event.team_side].append(
                AttributedExclusion(event.video_time_sec, event.period_number, lineup_id)
            )

    def _punish(self, lineup_id: UUID, entry: DraftEntry, moment: MatchMoment) -> None:
        definition_id = entry.event.event_definition_id
        definition = self._catalog[definition_id]
        if _is_timed_exclusion(definition):
            self._roster.exclude(lineup_id, moment, definition.penalty_duration_seconds)
        if definition_id in self._profile.disqualifying_event_ids or definition.is_disqualifying:
            self._roster.disqualify(lineup_id, moment)
        elif definition.foul_impact == FoulImpact.PERSONAL_FOUL:
            self._roster.add_personal_foul(lineup_id, moment)


def _is_timed_exclusion(definition: EventDefinition) -> bool:
    """Tell whether the event removes its player for a while.

    The time of a disqualifying foul tells how long the team is a player short.
    """
    return definition.penalty_duration_seconds is not None and not definition.is_disqualifying


def _dismissed_players(project: StudioProject) -> set[UUID | None]:
    """Return the players whose roster fouls without a row are only errors of the secretary."""
    hints = project.protocol.unplaced_roster_hints if project.protocol is not None else []
    open_ids = {hint.match_lineup_id for hint in project.open_roster_hints}
    return {hint.match_lineup_id for hint in hints} - open_ids


def _apply(entry: DraftEntry, decision: _Decision) -> None:
    event, player = entry.event, decision.player
    is_player_known = player is not None and not event.is_team_event
    event.match_lineup_id = player.id if player else None
    event.resolved_cap_number = player.number if is_player_known else None
    event.candidate_lineup_ids = decision.candidates
    event.cap_confidence = decision.cap_confidence
    event.review_reasons = list(dict.fromkeys(decision.reasons))
    event.needs_review = (
        player is None or bool(event.review_reasons) or entry.evidence.event_needs_review
    )


def _candidate(player: LineupEntry, score: float, reason: str) -> CandidateLineup:
    return CandidateLineup(
        match_lineup_id=player.id, cap_number=player.number, score=round(score, 4), reason=reason
    )


def _narrowed(context: AnalysisContext, players: Sequence[LineupEntry]) -> AnalysisContext:
    """Return the view of a team whose lineup is only the given players."""
    snapshot = context.snapshot.model_copy(update={"lineup": list(players)})
    return AnalysisContext(snapshot, context.profile, context.event_catalog, context.hints)


def _shows(
    evidence: StudioEventEvidence, player: LineupEntry | None, in_water: Sequence[LineupEntry]
) -> bool:
    """Tell whether the cap reading names this player of the ones in the water."""
    if player is None:
        return False
    reading = read_caps(evidence, {entry.number for entry in in_water})
    return reading is not None and reading.resolved_cap_number == player.number


def _inputs_of(
    evidence: StudioEventEvidence,
    candidate: Pass1EventCandidate,
    cap_result: CapResolutionResult | None,
) -> AttributionInputs:
    """Return the stored evidence in the form that the lineup decision needs."""
    actor = evidence.actor
    return AttributionInputs(
        candidate=candidate,
        cap_result=cap_result,
        actor=ActorEvidence(
            match_score=actor.match_score,
            team_class=TeamClass(actor.team_class),
            runner_up_margin=actor.runner_up_margin,
            has_ball_evidence=actor.has_ball_evidence,
        )
        if actor is not None
        else None,
        has_spatial_hint=evidence.has_spatial_hint,
        actor_match_tied=evidence.actor_match_tied,
        cap_ambiguous=evidence.cap_ambiguous,
        failure_reason=evidence.failure_reason,
        conflicting_event_nearby=evidence.conflicting_event_nearby,
        is_color_retry=evidence.is_color_retry,
    )
