"""Lineup-constrained resolution with strict non-guessing confidence gating."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from uuid import UUID

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.auto_confirm_gates import (
    ball_evidence_missing,
    goal_side_inconsistent,
    low_actor_margin,
    non_possession_actor_ambiguous,
)
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.failure_reasons import (
    REVIEW_ACTOR_TEAM_UNVERIFIED,
    REVIEW_BALL_EVIDENCE_MISSING,
    REVIEW_CAP_OUTSIDE_EVENT_ROLE,
    REVIEW_CONFLICTING_EVENT_NEARBY,
    REVIEW_GOAL_SIDE_INCONSISTENT,
    REVIEW_GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT,
    REVIEW_LOW_ACTOR_MARGIN,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
    REVIEW_OPPONENT_GOALKEEPER_SIDE,
    REVIEW_SHOT_ACTOR_AMBIGUOUS,
    REVIEW_WEAK_ACTOR_MATCH,
)
from video_analyzer.pass2.goalkeeper_attribution import (
    event_review_reasons,
    goalkeeper_entries,
    ranked_goalkeeper_candidates,
)
from video_analyzer.pass2.roster_filter import role_filtered_lineup
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.schemas.draft import CandidateLineup
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.profile import SportProfile

_MISSING_SPATIAL_HINT_REASON = "MISSING_ACTOR_SPATIAL_HINT"
_GOALKEEPER_EVENT_NON_GOALKEEPER_REASON = "GOALKEEPER_EVENT_NON_GOALKEEPER_ACTOR"

DEFAULT_MAX_CANDIDATES: int = 5
"""Ranked lineup candidates kept on an event for review."""

MIN_AUTO_CONFIRM_MATCH_SCORE: float = 0.35
"""Minimum actor-to-tracklet match score required to auto-confirm a lineup entry."""

_VERIFIED_TEAM_CLASSES = frozenset({TeamClass.TRACKED, TeamClass.GOALKEEPER})
"""Team classes that may auto-confirm.

``GOALKEEPER`` is only produced together with tracked-team evidence (a tracked label or cap
color plus goalkeeper evidence), so it identifies *our* goalkeeper. Goalkeeper evidence alone
(a solid red cap or a generic goalkeeper label, which both teams share) is classified
``UNKNOWN`` and therefore blocked here with ``ACTOR_TEAM_UNVERIFIED``.
"""


@dataclass(frozen=True, slots=True)
class ActorEvidence:
    """Strength and team identity of the tracklet the cap reading came from."""

    match_score: float
    team_class: TeamClass
    runner_up_margin: float | None = None
    """Best minus second-best actor score; ``None`` when no other tracklet was scored."""
    has_ball_evidence: bool | None = None
    """The tracklet was near the ball or held it (#207); ``None`` when unknown."""


@dataclass(frozen=True, slots=True)
class GateSignals:
    """Event-level auto-confirm signals that are independent of the chosen tracklet."""

    conflicting_event_nearby: bool = False
    """Another verified event lies within ``CONFLICT_WINDOW_SEC`` of this one."""
    min_actor_margin: float | None = None
    """Optional ``LOW_ACTOR_MARGIN`` threshold (``None`` keeps the gate off)."""


def _add_reason(review_reasons: list[str], reason: str) -> None:
    """Append ``reason`` unless it is already present, preserving insertion order."""
    if reason not in review_reasons:
        review_reasons.append(reason)


@dataclass(frozen=True, slots=True)
class LineupMatchOutcome:
    """Resolved lineup identity or ranked candidate suggestions for review."""

    match_lineup_id: UUID | None
    resolved_cap_number: int | None
    cap_confidence: float | None
    candidate_lineup_ids: list[CandidateLineup]
    needs_review: bool
    review_reasons: list[str]
    gate_outcomes: dict[str, bool] = field(default_factory=dict)
    """Auto-confirm gate name to ``True`` when that gate blocked the match (debug only)."""


def flag_for_review(
    outcome: LineupMatchOutcome,
    reason: str,
    candidates: list[CandidateLineup] | None = None,
) -> LineupMatchOutcome:
    """Send ``outcome`` to review for ``reason`` and record it as a blocking gate.

    Review-only: the lineup entry is cleared, never replaced. ``candidates`` replaces the
    ranked candidates when given (for example without the player the guardrail ruled out).
    """
    review_reasons = list(outcome.review_reasons)
    _add_reason(review_reasons, reason)
    return LineupMatchOutcome(
        match_lineup_id=None,
        resolved_cap_number=None,
        cap_confidence=outcome.cap_confidence,
        candidate_lineup_ids=outcome.candidate_lineup_ids if candidates is None else candidates,
        needs_review=True,
        review_reasons=review_reasons,
        gate_outcomes={**outcome.gate_outcomes, reason: True},
    )


def _needs_review_outcome(
    cap_confidence: float,
    candidates: list[CandidateLineup],
    review_reasons: list[str],
    gate_outcomes: dict[str, bool] | None = None,
) -> LineupMatchOutcome:
    """Build an unresolved outcome that keeps the ranked candidates for human review."""
    return LineupMatchOutcome(
        match_lineup_id=None,
        resolved_cap_number=None,
        cap_confidence=cap_confidence,
        candidate_lineup_ids=candidates,
        needs_review=True,
        review_reasons=review_reasons,
        gate_outcomes=dict(gate_outcomes or {}),
    )


def evaluate_gates(
    candidate: Pass1EventCandidate,
    profile: SportProfile,
    actor_evidence: ActorEvidence | None,
    signals: GateSignals | None = None,
) -> dict[str, bool]:
    """Evaluate the auto-confirm gates (``True`` means the gate blocks).

    The goalkeeper side check and the event-level gates of #179 and #235 (shot, nearby conflict,
    goal side, non-possession actor) are review-only and run without actor evidence. The score
    and team gates run only when the caller supplies evidence about the tracked actor.
    Goalkeeper-role events bypass the event-level gates: their actor comes from the goalkeeper
    role (#180), not from telling teammates apart. Shared by the pipeline and the offline
    ``replay-actor-gates`` command.
    """
    signals = signals or GateSignals()
    outcomes: dict[str, bool] = {}
    if actor_evidence is not None:
        outcomes[REVIEW_WEAK_ACTOR_MATCH] = (
            actor_evidence.match_score < MIN_AUTO_CONFIRM_MATCH_SCORE
        )
        outcomes[REVIEW_ACTOR_TEAM_UNVERIFIED] = (
            actor_evidence.team_class not in _VERIFIED_TEAM_CLASSES
        )
    event_id = candidate.definition.event_definition_id
    outcomes[REVIEW_OPPONENT_GOALKEEPER_SIDE] = profile.goalkeeper_side_violation(
        event_id, candidate.effective_attack_direction(), candidate.observed_goal_side()
    )
    if not profile.is_goalkeeper_event(event_id):
        outcomes.update(_ambiguity_gates(candidate, profile, actor_evidence, signals))
    return outcomes


def _ambiguity_gates(
    candidate: Pass1EventCandidate,
    profile: SportProfile,
    actor_evidence: ActorEvidence | None,
    signals: GateSignals,
) -> dict[str, bool]:
    """Gates for events where spatial matching cannot tell the right teammate apart (#179).

    Candidates stay ranked; these gates only stop the auto-confirmation. The ball-evidence
    gate of #207 needs actor evidence and runs only on ball-action events.
    """
    event_id = candidate.definition.event_definition_id
    outcomes = {
        REVIEW_SHOT_ACTOR_AMBIGUOUS: (
            candidate.definition.is_shot or profile.is_shot_action_event(event_id)
        ),
        REVIEW_CONFLICTING_EVENT_NEARBY: signals.conflicting_event_nearby,
        REVIEW_GOAL_SIDE_INCONSISTENT: goal_side_inconsistent(candidate, profile),
        REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS: non_possession_actor_ambiguous(candidate, profile),
    }
    if actor_evidence is None:
        return outcomes
    if signals.min_actor_margin is not None:
        outcomes[REVIEW_LOW_ACTOR_MARGIN] = low_actor_margin(
            actor_evidence.runner_up_margin, signals.min_actor_margin
        )
    missing_ball = ball_evidence_missing(candidate, profile, actor_evidence.has_ball_evidence)
    if missing_ball is not None:
        outcomes[REVIEW_BALL_EVIDENCE_MISSING] = missing_ball
    return outcomes


class LineupMatcher:
    """Resolves cap predictions to matchLineupId strictly within the tracked team's lineup."""

    def __init__(self, min_actor_margin: float | None = None) -> None:
        """Create a matcher.

        Args:
            min_actor_margin: Threshold of the optional ``LOW_ACTOR_MARGIN`` gate. ``None``
                (the default) keeps it off: on v3 it would also block a correct auto-confirm.
        """
        self._min_actor_margin = min_actor_margin

    def resolve(
        self,
        candidate: Pass1EventCandidate,
        cap_result: CapResolutionResult | None,
        context: AnalysisContext,
        min_cap_confidence: float,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        has_spatial_hint: bool = True,
        actor_match_tied: bool = False,
        cap_ambiguous: bool = False,
        pass2_failure_reason: str | None = None,
        actor_evidence: ActorEvidence | None = None,
        conflicting_event_nearby: bool = False,
    ) -> LineupMatchOutcome:
        """Resolve a candidate to a lineup entry, or explain why it stays unresolved.

        Args:
            actor_evidence: Match score and team class of the tracked actor. When given, weak
                or team-unverified actors (and goalkeeper events on the wrong goal side) block
                auto-confirmation. They never force a pick.
            pass2_failure_reason: Specific reason Pass 2 produced no cap reading (see
                ``Pass2FailureReason``). When omitted and ``cap_result`` is None, the legacy
                ``NO_PLAYER_TRACKLET_MATCHED`` reason is used.
            conflicting_event_nearby: Another verified event lies within 1.0 s of this one;
                spatial matching cannot tell the two actors apart, so both go to review.
        """
        team_lineup = role_filtered_lineup(
            context.lineup, candidate.definition.event_definition_id, context.profile
        )
        by_number = self._entries_by_number(team_lineup)

        missing_spatial_hint = (not has_spatial_hint) or (candidate.actor_bbox_normalized is None)
        review_reasons = self._initial_review_reasons(candidate, actor_match_tied, cap_ambiguous)

        if cap_result is None:
            return self._no_cap_outcome(
                candidate,
                context,
                review_reasons,
                missing_spatial_hint,
                max_candidates,
                pass2_failure_reason,
            )

        ranked_candidates = self._build_ranked_candidates(
            cap_result=cap_result,
            by_number=by_number,
            team_lineup=team_lineup,
            candidate=candidate,
            max_candidates=max_candidates,
            profile=context.profile,
        )
        if missing_spatial_hint:
            _add_reason(review_reasons, _MISSING_SPATIAL_HINT_REASON)
        signals = GateSignals(conflicting_event_nearby, self._min_actor_margin)
        gate_outcomes = self._apply_gates(
            candidate, context, actor_evidence, review_reasons, signals
        )

        resolved_num = cap_result.resolved_cap_number
        matching_entries = by_number.get(resolved_num, []) if resolved_num is not None else []
        self._flag_out_of_role_reading(
            review_reasons, candidate, context, team_lineup, resolved_num
        )

        # Collision guard: never pick arbitrarily if two lineup entries share the same cap number,
        # checked on the whole lineup so the role filter cannot hide a cross-role duplicate.
        if self._is_duplicate_cap(context.lineup, resolved_num):
            _add_reason(review_reasons, "DUPLICATE_CAP_NUMBER_IN_LINEUP")
            return _needs_review_outcome(
                cap_result.confidence, ranked_candidates, review_reasons, gate_outcomes
            )

        # Strict non-guessing threshold guard
        if not matching_entries or cap_result.confidence < min_cap_confidence:
            _add_reason(review_reasons, "LOW_CAP_CONFIDENCE")
            return _needs_review_outcome(
                cap_result.confidence, ranked_candidates, review_reasons, gate_outcomes
            )

        # Unhinted, tied-track, or ambiguous-cap matches must never auto-confirm a lineup entry
        if missing_spatial_hint or actor_match_tied or cap_ambiguous or any(gate_outcomes.values()):
            return _needs_review_outcome(
                round(cap_result.confidence, 4), ranked_candidates, review_reasons, gate_outcomes
            )

        chosen = matching_entries[0]
        role_reason = self._role_mismatch_reason(candidate, chosen, context.profile)
        if role_reason is not None:
            _add_reason(review_reasons, role_reason)
            return _needs_review_outcome(
                round(cap_result.confidence, 4), ranked_candidates, review_reasons, gate_outcomes
            )

        return LineupMatchOutcome(
            match_lineup_id=chosen.id,
            resolved_cap_number=chosen.number,
            cap_confidence=round(cap_result.confidence, 4),
            candidate_lineup_ids=ranked_candidates,
            needs_review=candidate.needs_review or len(review_reasons) > 0,
            review_reasons=review_reasons,
            gate_outcomes=gate_outcomes,
        )

    def lineup_candidates(
        self,
        candidate: Pass1EventCandidate,
        context: AnalysisContext,
        exclude_caps: frozenset[int] = frozenset(),
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
    ) -> list[CandidateLineup]:
        """Team lineup candidates for review without a usable cap reading.

        Args:
            exclude_caps: Caps ruled out as the actor, e.g. the scorer of the goal an assist
                leads to (#207). They are left out before the list is cut to ``max_candidates``.
        """
        role_lineup = role_filtered_lineup(
            context.lineup, candidate.definition.event_definition_id, context.profile
        )
        lineup = [entry for entry in role_lineup if entry.number not in exclude_caps]
        return self._fallback_candidates(candidate, lineup, max_candidates, context.profile)

    @staticmethod
    def _is_duplicate_cap(lineup: list[LineupEntry], cap_number: int | None) -> bool:
        """Return True when more than one entry of the whole lineup wears ``cap_number``."""
        return cap_number is not None and sum(e.number == cap_number for e in lineup) > 1

    @staticmethod
    def _entries_by_number(lineup: list[LineupEntry]) -> dict[int, list[LineupEntry]]:
        """Group ``lineup`` entries by cap number."""
        by_number: dict[int, list[LineupEntry]] = defaultdict(list)
        for entry in lineup:
            by_number[entry.number].append(entry)
        return by_number

    @classmethod
    def _flag_out_of_role_reading(
        cls,
        review_reasons: list[str],
        candidate: Pass1EventCandidate,
        context: AnalysisContext,
        role_lineup: list[LineupEntry],
        resolved_num: int | None,
    ) -> None:
        """Record why a reading of a lineup cap outside the event's role never resolves (#210).

        The role-filtered roster holds no entry for such a reading, so the event stays in review
        with role-valid candidates; the specific role reason keeps the reviewer informed.
        """
        in_role = {entry.id for entry in role_lineup}
        for entry in context.lineup:
            if entry.number == resolved_num and entry.id not in in_role:
                reason = cls._role_mismatch_reason(candidate, entry, context.profile)
                _add_reason(review_reasons, reason or REVIEW_CAP_OUTSIDE_EVENT_ROLE)
                return

    @classmethod
    def _apply_gates(
        cls,
        candidate: Pass1EventCandidate,
        context: AnalysisContext,
        actor_evidence: ActorEvidence | None,
        review_reasons: list[str],
        signals: GateSignals,
    ) -> dict[str, bool]:
        """Evaluate the gates and append the reason of every blocking gate."""
        outcomes = cls._evaluate_gates(candidate, context, actor_evidence, signals)
        for gate_reason in (reason for reason, blocked in outcomes.items() if blocked):
            _add_reason(review_reasons, gate_reason)
        return outcomes

    @staticmethod
    def _evaluate_gates(
        candidate: Pass1EventCandidate,
        context: AnalysisContext,
        actor_evidence: ActorEvidence | None,
        signals: GateSignals | None = None,
    ) -> dict[str, bool]:
        """Evaluate the auto-confirm gates for ``context`` (see :func:`evaluate_gates`)."""
        return evaluate_gates(candidate, context.profile, actor_evidence, signals)

    @classmethod
    def _role_mismatch_reason(
        cls,
        candidate: Pass1EventCandidate,
        chosen: LineupEntry,
        profile: SportProfile,
    ) -> str | None:
        """Return the review reason when the event contradicts the chosen player's role.

        Review-only: the ranked candidates are kept and the actor is never reassigned.
        """
        if cls._is_goalkeeper_event_on_field_player(candidate, chosen, profile):
            return _GOALKEEPER_EVENT_NON_GOALKEEPER_REASON
        if cls._is_field_only_event_on_goalkeeper(candidate, chosen, profile):
            return REVIEW_GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT
        return None

    @staticmethod
    def _is_goalkeeper_event_on_field_player(
        candidate: Pass1EventCandidate,
        chosen: LineupEntry,
        profile: SportProfile,
    ) -> bool:
        """Return True when a goalkeeper-only event would be confirmed on a field player."""
        return profile.is_goalkeeper_event(
            candidate.definition.event_definition_id
        ) and not profile.is_goalkeeper(chosen.position_id)

    @staticmethod
    def _is_field_only_event_on_goalkeeper(
        candidate: Pass1EventCandidate,
        chosen: LineupEntry,
        profile: SportProfile,
    ) -> bool:
        """Return True when an event a goalkeeper can never perform would be confirmed on one."""
        return profile.is_field_only_event(
            candidate.definition.event_definition_id
        ) and profile.is_goalkeeper(chosen.position_id)

    def _no_cap_outcome(
        self,
        candidate: Pass1EventCandidate,
        context: AnalysisContext,
        review_reasons: list[str],
        missing_spatial_hint: bool,
        max_candidates: int,
        pass2_failure_reason: str | None,
    ) -> LineupMatchOutcome:
        """Build the unresolved outcome used when Pass 2 produced no cap reading."""
        _add_reason(review_reasons, pass2_failure_reason or "NO_PLAYER_TRACKLET_MATCHED")
        if missing_spatial_hint:
            _add_reason(review_reasons, _MISSING_SPATIAL_HINT_REASON)
        return LineupMatchOutcome(
            match_lineup_id=None,
            resolved_cap_number=None,
            cap_confidence=None,
            candidate_lineup_ids=self._fallback_candidates(
                candidate,
                role_filtered_lineup(
                    context.lineup, candidate.definition.event_definition_id, context.profile
                ),
                max_candidates,
                context.profile,
            ),
            needs_review=True,
            review_reasons=review_reasons,
        )

    @staticmethod
    def _initial_review_reasons(
        candidate: Pass1EventCandidate,
        actor_match_tied: bool,
        cap_ambiguous: bool,
    ) -> list[str]:
        """Seed review reasons from Pass 1 plus the Pass 2 tracking/ambiguity signals."""
        review_reasons = event_review_reasons(candidate)
        if actor_match_tied:
            _add_reason(review_reasons, "TIED_ACTOR_TRACKLET_MATCH")
        if cap_ambiguous:
            _add_reason(review_reasons, "AMBIGUOUS_CAP_DETECTION")
        return review_reasons

    @staticmethod
    def _build_ranked_candidates(
        cap_result: CapResolutionResult,
        by_number: dict[int, list[LineupEntry]],
        team_lineup: list[LineupEntry],
        candidate: Pass1EventCandidate,
        max_candidates: int,
        profile: SportProfile,
    ) -> list[CandidateLineup]:
        scored: list[CandidateLineup] = []
        seen_ids: set[UUID] = set()

        for num, score in sorted(
            cap_result.candidate_scores.items(), key=lambda kv: kv[1], reverse=True
        ):
            for entry in by_number.get(num, []):
                scored.append(
                    CandidateLineup(
                        match_lineup_id=entry.id,
                        cap_number=entry.number,
                        score=round(max(0.0, min(1.0, score)), 4),
                        reason=cap_result.reasoning or f"Matched cap #{entry.number}",
                    )
                )
                seen_ids.add(entry.id)

        if not scored:
            return LineupMatcher._fallback_candidates(
                candidate, team_lineup, max_candidates, profile
            )

        return scored[:max_candidates]

    @staticmethod
    def _fallback_candidates(
        candidate: Pass1EventCandidate,
        team_lineup: list[LineupEntry],
        max_candidates: int,
        profile: SportProfile,
    ) -> list[CandidateLineup]:
        """Candidates for review when no cap reading ranks the lineup.

        Strict goalkeeper events (#180) list the goalkeepers only, never a field player. The
        pipeline attributes them before actor matching; this keeps direct callers consistent.
        """
        event_id = candidate.definition.event_definition_id
        if profile.is_strict_goalkeeper_event(event_id):
            goalkeepers = goalkeeper_entries(team_lineup, profile)
            return ranked_goalkeeper_candidates(goalkeepers, None)[:max_candidates]
        if profile.is_goalkeeper_event(event_id):
            gks = [e for e in team_lineup if profile.is_goalkeeper(e.position_id)]
            others = [e for e in team_lineup if not profile.is_goalkeeper(e.position_id)]
            ordered = gks + others
            return [
                CandidateLineup(
                    match_lineup_id=e.id,
                    cap_number=e.number,
                    score=0.45 if profile.is_goalkeeper(e.position_id) else 0.1,
                    reason=(
                        "Goalkeeper role heuristic"
                        if profile.is_goalkeeper(e.position_id)
                        else "Roster fallback"
                    ),
                )
                for e in ordered[:max_candidates]
            ]

        return [
            CandidateLineup(
                match_lineup_id=e.id,
                cap_number=e.number,
                score=0.1,
                reason="Team lineup candidate",
            )
            for e in team_lineup[:max_candidates]
        ]
