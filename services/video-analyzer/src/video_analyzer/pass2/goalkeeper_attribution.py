"""Deterministic goalkeeper attribution for strict goalkeeper-role events (#180).

A conceded goal and a save are always credited to the tracked team's goalkeeper, so their actor
comes from the lineup role, not from spatial matching, crops or cap OCR:

* **One goalkeeper** in the lineup: auto-confirm that goalkeeper, unless an exclusion-class
  event attributed to that goalkeeper lies within the look-back window of *active* play time
  before the event (``GOALKEEPER_RECENTLY_EXCLUDED``): another player then guards the goal, so a
  person has to decide. The window is as long as an exclusion of the match (#282). Exclusions
  themselves always stay in review (#235); see :func:`exclusion_actor_id` for the player such an
  exclusion counts against.
* **Two or more goalkeepers**: the candidates are the goalkeepers only and the event stays in
  review (``MULTIPLE_GOALKEEPERS_IN_LINEUP``). The lineup has no starter flag and goalkeepers
  may rotate, so the event is never auto-confirmed. Without a starting-goalkeeper hint no cap is
  resolved. With a hint that matches a goalkeeper, that goalkeeper is ranked first and resolved
  (``STARTING_GOALKEEPER_ASSUMED``, still in review, #201), unless the same guardrails as the
  single-goalkeeper case block it: a recent exclusion of the hinted goalkeeper
  (``GOALKEEPER_RECENTLY_EXCLUDED``) or an ``OPPONENT_GOALKEEPER_SIDE`` violation.
* **No goalkeeper**: review (``NO_GOALKEEPER_IN_LINEUP``) with no candidates.

Event-level review reasons from Pass 1 (low event confidence, verifier notes) and the existing
``OPPONENT_GOALKEEPER_SIDE`` check are kept. The auto-confirm gates of #179 never apply here.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from video_analyzer.pass1.goal_linker import Interval, active_time_between
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.failure_reasons import (
    REVIEW_GOALKEEPER_RECENTLY_EXCLUDED,
    REVIEW_MULTIPLE_GOALKEEPERS_IN_LINEUP,
    REVIEW_NO_GOALKEEPER_IN_LINEUP,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
    REVIEW_OPPONENT_GOALKEEPER_SIDE,
    REVIEW_STARTING_GOALKEEPER_ASSUMED,
)
from video_analyzer.schemas.draft import CandidateLineup
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile

LOW_EVENT_CONFIDENCE_THRESHOLD: float = 0.80
"""Pass 1 confidence below which an event is flagged ``LOW_EVENT_CONFIDENCE``."""
REVIEW_LOW_EVENT_CONFIDENCE = "LOW_EVENT_CONFIDENCE"

ONLY_GOALKEEPER_SCORE: float = 1.0
GOALKEEPER_CANDIDATE_SCORE: float = 0.5
HINTED_GOALKEEPER_SCORE: float = 0.6
OTHER_GOALKEEPER_SCORE: float = 0.4

_ONLY_GOALKEEPER_REASON = "Only goalkeeper in lineup"
_GOALKEEPER_REASON = "Goalkeeper in lineup"
_HINTED_GOALKEEPER_REASON = "Starting goalkeeper hint"
# Exclusions are compared in whole milliseconds, as the goal linker reports active time.
_TIME_DECIMALS = 3

GOALKEEPER_ATTRIBUTION_REASONS: frozenset[str] = frozenset(
    {
        REVIEW_GOALKEEPER_RECENTLY_EXCLUDED,
        REVIEW_MULTIPLE_GOALKEEPERS_IN_LINEUP,
        REVIEW_NO_GOALKEEPER_IN_LINEUP,
        REVIEW_STARTING_GOALKEEPER_ASSUMED,
    }
)
"""Reason codes :func:`attribute_goalkeeper` derives from the lineup; a replay recomputes them."""


@dataclass(frozen=True, slots=True)
class GoalkeeperRules:
    """Profile data driving the attribution (empty rules attribute nothing)."""

    strict_event_ids: frozenset[EventDefinitionId] = frozenset()
    exclusion_event_ids: frozenset[EventDefinitionId] = frozenset()
    exclusion_lookback_sec: float = 0.0

    @classmethod
    def for_profile(
        cls, profile: SportProfile, exclusion_lookback_sec: float | None = None
    ) -> GoalkeeperRules:
        """Read the strict goalkeeper and exclusion definitions of ``profile``.

        Args:
            profile: Supplies the definitions.
            exclusion_lookback_sec: Duration of an exclusion in this match, see
                :func:`~video_analyzer.sport.profile.resolve_exclusion_duration_sec`; ``None``
                for the default of the profile.
        """
        if exclusion_lookback_sec is None:
            exclusion_lookback_sec = profile.goalkeeper_exclusion_lookback_sec
        return cls(
            strict_event_ids=profile.strict_goalkeeper_event_ids,
            exclusion_event_ids=profile.goalkeeper_exclusion_event_ids,
            exclusion_lookback_sec=exclusion_lookback_sec,
        )

    def applies_to(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True when the event is attributed from the goalkeeper role."""
        return event_definition_id in self.strict_event_ids

    def is_exclusion(self, event_definition_id: EventDefinitionId) -> bool:
        """Return True when the event removes its actor from play (exclusion or red card)."""
        return event_definition_id in self.exclusion_event_ids


@dataclass(frozen=True, slots=True)
class AttributedExclusion:
    """An exclusion-class event whose actor is a known lineup entry."""

    video_time_sec: float
    period_number: int
    match_lineup_id: UUID


@dataclass(frozen=True, slots=True)
class GoalkeeperContext:
    """Match-level inputs shared by every goalkeeper attribution of a job."""

    lineup: Sequence[LineupEntry]
    profile: SportProfile
    starting_goalkeeper_cap: int | None = None
    exclusions: Sequence[AttributedExclusion] = ()
    stoppage_intervals: Mapping[int, Sequence[Interval]] = field(default_factory=dict)
    exclusion_lookback_sec: float | None = None
    """Duration of an exclusion in this match, ``None`` for the default of the profile."""

    @property
    def rules(self) -> GoalkeeperRules:
        return GoalkeeperRules.for_profile(self.profile, self.exclusion_lookback_sec)


@dataclass(frozen=True, slots=True)
class GoalkeeperAttribution:
    """Actor decision for one strict goalkeeper event."""

    match_lineup_id: UUID | None
    resolved_cap_number: int | None
    candidate_lineup_ids: list[CandidateLineup]
    needs_review: bool
    review_reasons: list[str]
    reason_code: str | None
    """Goalkeeper-specific decision reason, ``None`` when the single goalkeeper is confirmed."""

    @property
    def auto_confirmed(self) -> bool:
        return self.match_lineup_id is not None and not self.needs_review

    def to_debug_dict(self) -> dict[str, object]:
        """Debug-only summary written next to the Pass 2 event record."""
        return {
            "reasonCode": self.reason_code,
            "matchLineupId": str(self.match_lineup_id) if self.match_lineup_id else None,
            "resolvedCapNumber": self.resolved_cap_number,
            "candidateCaps": [item.cap_number for item in self.candidate_lineup_ids],
            "autoConfirmed": self.auto_confirmed,
        }


def goalkeeper_entries(lineup: Sequence[LineupEntry], profile: SportProfile) -> list[LineupEntry]:
    """Goalkeeper lineup entries, in lineup order."""
    return [entry for entry in lineup if profile.is_goalkeeper(entry.position_id)]


def ranked_goalkeeper_candidates(
    goalkeepers: Sequence[LineupEntry], starting_goalkeeper_cap: int | None
) -> list[CandidateLineup]:
    """Goalkeeper-only candidates; the hinted starter, when present, is ranked first."""
    if all(entry.number != starting_goalkeeper_cap for entry in goalkeepers):
        return [_goalkeeper_candidate(entry, GOALKEEPER_CANDIDATE_SCORE) for entry in goalkeepers]
    hinted = [entry for entry in goalkeepers if entry.number == starting_goalkeeper_cap]
    others = [entry for entry in goalkeepers if entry.number != starting_goalkeeper_cap]
    return [
        _candidate(entry, HINTED_GOALKEEPER_SCORE, _HINTED_GOALKEEPER_REASON) for entry in hinted
    ] + [_goalkeeper_candidate(entry, OTHER_GOALKEEPER_SCORE) for entry in others]


def event_review_reasons(candidate: Pass1EventCandidate) -> list[str]:
    """Pass 1 event-level review reasons, plus ``LOW_EVENT_CONFIDENCE`` when it applies."""
    reasons: list[str] = list(dict.fromkeys(candidate.review_reasons))
    if candidate.confidence < LOW_EVENT_CONFIDENCE_THRESHOLD:
        _add_reason(reasons, REVIEW_LOW_EVENT_CONFIDENCE)
    return reasons


def recently_excluded(
    goalkeeper: LineupEntry, candidate: Pass1EventCandidate, context: GoalkeeperContext
) -> bool:
    """True when an exclusion of ``goalkeeper`` precedes the event within the look-back window.

    Only exclusions of the same period count, and the gap is measured in active play time:
    the verified stoppage intervals of that period are subtracted.
    """
    lookback = context.rules.exclusion_lookback_sec
    intervals = context.stoppage_intervals.get(candidate.period_number, ())
    for exclusion in context.exclusions:
        if (
            exclusion.match_lineup_id != goalkeeper.id
            or exclusion.period_number != candidate.period_number
            or exclusion.video_time_sec > candidate.video_time_sec
        ):
            continue
        gap = active_time_between(intervals, exclusion.video_time_sec, candidate.video_time_sec)
        if round(gap, _TIME_DECIMALS) <= lookback:
            return True
    return False


def attribute_goalkeeper(
    candidate: Pass1EventCandidate, context: GoalkeeperContext
) -> GoalkeeperAttribution:
    """Attribute a strict goalkeeper event from the lineup roles (see the module docstring)."""
    reasons = event_review_reasons(candidate)
    profile = context.profile
    event_id = candidate.definition.event_definition_id
    side_violation = profile.goalkeeper_side_violation(
        event_id, candidate.effective_attack_direction(), candidate.observed_goal_side()
    )
    if side_violation:
        _add_reason(reasons, REVIEW_OPPONENT_GOALKEEPER_SIDE)
    goalkeepers = goalkeeper_entries(context.lineup, profile)
    if not goalkeepers:
        return _review([], reasons, REVIEW_NO_GOALKEEPER_IN_LINEUP)
    if len(goalkeepers) > 1:
        return _attribute_among_goalkeepers(
            goalkeepers, candidate, context, reasons, side_violation
        )
    goalkeeper = goalkeepers[0]
    if recently_excluded(goalkeeper, candidate, context):
        candidates = [_goalkeeper_candidate(goalkeeper, GOALKEEPER_CANDIDATE_SCORE)]
        return _review(candidates, reasons, REVIEW_GOALKEEPER_RECENTLY_EXCLUDED)
    candidates = [_candidate(goalkeeper, ONLY_GOALKEEPER_SCORE, _ONLY_GOALKEEPER_REASON)]
    if side_violation:
        return _review(candidates, reasons, None)
    return GoalkeeperAttribution(
        match_lineup_id=goalkeeper.id,
        resolved_cap_number=goalkeeper.number,
        candidate_lineup_ids=candidates,
        needs_review=candidate.needs_review or bool(reasons),
        review_reasons=reasons,
        reason_code=None,
    )


def exclusion_actor_id(
    match_lineup_id: UUID | None,
    candidate_ids: Sequence[UUID],
    pass2_reasons: Collection[str],
) -> UUID | None:
    """Lineup entry an exclusion counts against in the look-back window (#235).

    The non-possession gate clears the lineup entry of every exclusion, but its cap reading still
    warns that the goalkeeper may be out of play. When that gate is the only Pass 2 reason, the
    top-ranked candidate is the entry the gate cleared, so it is used here. This can only send
    a later goalkeeper event to review; it never confirms a player.

    Args:
        match_lineup_id: Resolved lineup entry of the exclusion, if any.
        candidate_ids: Ranked candidate lineup entries of the exclusion.
        pass2_reasons: Review reasons Pass 2 added to the exclusion (no event-level reasons).
    """
    if match_lineup_id is not None:
        return match_lineup_id
    if set(pass2_reasons) != {REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS} or not candidate_ids:
        return None
    return candidate_ids[0]


def collect_attributed_exclusions(
    events: Sequence[tuple[Pass1EventCandidate, UUID | None]], rules: GoalkeeperRules
) -> list[AttributedExclusion]:
    """Exclusion-class events whose actor resolved to a lineup entry (others are skipped)."""
    return [
        AttributedExclusion(event.video_time_sec, event.period_number, lineup_id)
        for event, lineup_id in events
        if lineup_id is not None and rules.is_exclusion(event.definition.event_definition_id)
    ]


def _attribute_among_goalkeepers(
    goalkeepers: Sequence[LineupEntry],
    candidate: Pass1EventCandidate,
    context: GoalkeeperContext,
    reasons: list[str],
    side_violation: bool,
) -> GoalkeeperAttribution:
    """Two or more goalkeepers: resolve the hinted starter in review, unless a guardrail blocks.

    The hint never auto-confirms: goalkeepers may rotate and the lineup has no starter flag.
    """
    candidates = ranked_goalkeeper_candidates(goalkeepers, context.starting_goalkeeper_cap)
    hinted = _hinted_goalkeeper(goalkeepers, context.starting_goalkeeper_cap)
    if hinted is None or side_violation:
        return _review(candidates, reasons, REVIEW_MULTIPLE_GOALKEEPERS_IN_LINEUP)
    if recently_excluded(hinted, candidate, context):
        _add_reason(reasons, REVIEW_MULTIPLE_GOALKEEPERS_IN_LINEUP)
        return _review(candidates, reasons, REVIEW_GOALKEEPER_RECENTLY_EXCLUDED)
    _add_reason(reasons, REVIEW_STARTING_GOALKEEPER_ASSUMED)
    _add_reason(reasons, REVIEW_MULTIPLE_GOALKEEPERS_IN_LINEUP)
    return GoalkeeperAttribution(
        match_lineup_id=hinted.id,
        resolved_cap_number=hinted.number,
        candidate_lineup_ids=candidates,
        needs_review=True,
        review_reasons=reasons,
        reason_code=REVIEW_STARTING_GOALKEEPER_ASSUMED,
    )


def _hinted_goalkeeper(
    goalkeepers: Sequence[LineupEntry], starting_goalkeeper_cap: int | None
) -> LineupEntry | None:
    """The goalkeeper whose cap matches the hint; ``None`` without a hint or a unique match."""
    if starting_goalkeeper_cap is None:
        return None
    hinted = [entry for entry in goalkeepers if entry.number == starting_goalkeeper_cap]
    return hinted[0] if len(hinted) == 1 else None


def _review(
    candidates: list[CandidateLineup], reasons: list[str], reason_code: str | None
) -> GoalkeeperAttribution:
    if reason_code is not None:
        _add_reason(reasons, reason_code)
    return GoalkeeperAttribution(
        match_lineup_id=None,
        resolved_cap_number=None,
        candidate_lineup_ids=candidates,
        needs_review=True,
        review_reasons=reasons,
        reason_code=reason_code,
    )


def _candidate(entry: LineupEntry, score: float, reason: str) -> CandidateLineup:
    return CandidateLineup(
        match_lineup_id=entry.id, cap_number=entry.number, score=score, reason=reason
    )


def _goalkeeper_candidate(entry: LineupEntry, score: float) -> CandidateLineup:
    return _candidate(entry, score, _GOALKEEPER_REASON)


def _add_reason(reasons: list[str], reason: str) -> None:
    if reason not in reasons:
        reasons.append(reason)
