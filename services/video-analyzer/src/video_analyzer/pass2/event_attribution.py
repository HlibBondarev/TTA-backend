"""The lineup decision of one tracked event, made from what Pass 2 recorded about it.

The pipeline decides right after the cap reading. Match Studio decides again from the persisted
inputs whenever the players in the water change, so both use this module and cannot drift apart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.cap_color_retry import REVIEW_OCR_CAP_COLOR_RETRY
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapQuestion, CapResolutionResult
from video_analyzer.pass2.color_constants import cap_color_rejected
from video_analyzer.pass2.crop_selector import SelectedCrops
from video_analyzer.pass2.failure_reasons import REVIEW_OCR_CAP_COLOR_MISMATCH
from video_analyzer.pass2.lineup_matcher import (
    DEFAULT_MAX_CANDIDATES,
    ActorEvidence,
    LineupMatcher,
    LineupMatchOutcome,
    flag_for_review,
)
from video_analyzer.sport.context import AnalysisContext

REVIEW_CAP_COLOR_HINT_MISMATCH = "CAP_COLOR_HINT_MISMATCH"
"""Review reason: Pass 1 saw the actor in another cap color than the team wears."""


@dataclass(frozen=True, slots=True)
class AttributionInputs:
    """Everything the lineup decision of one event depends on besides the lineup itself."""

    candidate: Pass1EventCandidate
    cap_result: CapResolutionResult | None = None
    actor: ActorEvidence | None = None
    has_spatial_hint: bool = False
    actor_match_tied: bool = False
    cap_ambiguous: bool = False
    # Why there is no cap reading, if there is none.
    failure_reason: str | None = None
    conflicting_event_nearby: bool = False
    # The reading belongs to the runner-up: the first pick wore the wrong cap color (#208).
    is_color_retry: bool = False


@dataclass(frozen=True, slots=True)
class Pass2EventRecord:
    """What Pass 2 saw of one event, for callers that keep it longer than the frames."""

    inputs: AttributionInputs
    shot_direction_inconsistent: bool = False
    crop_sheet_jpeg: bytes | None = None
    # Sheet of the runner-up, kept only if it was read.
    retry_crop_sheet_jpeg: bytes | None = None


def resolve_attribution(
    inputs: AttributionInputs,
    matcher: LineupMatcher,
    context: AnalysisContext,
    min_cap_confidence: float,
    max_candidates: int = DEFAULT_MAX_CANDIDATES,
) -> LineupMatchOutcome:
    """Resolve the lineup entry from one cap reading, then apply the cap color guard.

    An accepted cap color retry never confirms a player: the event already showed one wrong
    pick, so the runner-up's reading only ranks the candidates (``OCR_CAP_COLOR_RETRY``).

    Args:
        inputs: What Pass 1 and Pass 2 found out about the event.
        matcher: Resolves cap numbers within a lineup.
        context: Team perspective; its lineup holds the players who may be the actor.
        min_cap_confidence: Confidence a reading needs to confirm a player.
        max_candidates: Ranked players kept on an event for review.
    """
    cap_result = inputs.cap_result
    outcome = matcher.resolve(
        candidate=inputs.candidate,
        cap_result=cap_result,
        context=context,
        min_cap_confidence=min_cap_confidence,
        max_candidates=max_candidates,
        has_spatial_hint=inputs.has_spatial_hint,
        actor_match_tied=inputs.actor_match_tied,
        cap_ambiguous=inputs.cap_ambiguous,
        pass2_failure_reason=inputs.failure_reason,
        actor_evidence=inputs.actor,
        conflicting_event_nearby=inputs.conflicting_event_nearby,
    )
    outcome = apply_cap_color_guard(
        outcome,
        inputs.candidate,
        expected_cap_color(inputs.candidate, context),
        cap_result.observed_cap_color if cap_result else None,
        tile_cap_colors=cap_result.tile_cap_colors if cap_result else (),
        opponent_cap_color=context.hints.opponent_cap_color_hint,
    )
    return (
        flag_for_review(outcome, REVIEW_OCR_CAP_COLOR_RETRY) if inputs.is_color_retry else outcome
    )


def expected_cap_color(candidate: Pass1EventCandidate, context: AnalysisContext) -> str | None:
    """Cap color the acting player of ``candidate`` should wear, if that is known."""
    return context.profile.expected_actor_cap_color(
        candidate.definition.event_definition_id, context.tracked_cap_color_hint
    )


def read_cap(
    resolver: BaseCapResolver,
    crops: SelectedCrops,
    candidate: Pass1EventCandidate,
    context: AnalysisContext,
    allowed_cap_numbers: list[int],
) -> CapResolutionResult:
    """Let a resolver read the cap of the acting player.

    Args:
        resolver: Reads the number and the color of a cap.
        crops: Cap crops of the player.
        candidate: Event of the player.
        context: Team perspective; it tells the cap colors.
        allowed_cap_numbers: Caps that the player may wear.
    """
    question = cap_question(candidate, context, allowed_cap_numbers)
    return resolver.resolve(selected_crops=crops, **question)


def cap_question(
    candidate: Pass1EventCandidate, context: AnalysisContext, allowed_cap_numbers: list[int]
) -> CapQuestion:
    """Return what a resolver has to know to read the cap of the acting player.

    Args:
        candidate: Event of the player.
        context: Team perspective; it tells the cap colors.
        allowed_cap_numbers: Caps that the player may wear.
    """
    profile = context.profile
    return CapQuestion(
        allowed_cap_numbers=allowed_cap_numbers,
        cap_color_hint=expected_cap_color(candidate, context) or candidate.cap_color_hint,
        crop_subject=profile.pass2_crop_subject,
        occlusion_hint=profile.pass2_occlusion_hint,
        opponent_cap_color=context.hints.opponent_cap_color_hint,
        goalkeeper_cap_color=profile.goalkeeper_cap_color,
    )


def reading_rejected(
    candidate: Pass1EventCandidate, cap: CapResolutionResult, context: AnalysisContext
) -> bool:
    """The cap reading's colors contradict the expected actor (``OCR_CAP_COLOR_MISMATCH``)."""
    return cap_color_rejected(
        cap.observed_cap_color,
        cap.tile_cap_colors,
        expected_cap_color(candidate, context),
        context.hints.opponent_cap_color_hint,
    )


def apply_cap_color_guard(
    outcome: LineupMatchOutcome,
    candidate: Pass1EventCandidate,
    tracked_team_hint: str | None,
    observed_cap_color: str | None = None,
    *,
    tile_cap_colors: tuple[str | None, ...] = (),
    opponent_cap_color: str | None = None,
) -> LineupMatchOutcome:
    """Block auto-confirmation when a cap color contradicts the expected actor.

    ``tracked_team_hint`` is the cap color the acting player is expected to wear: the tracked
    team's color, or the sport's goalkeeper color for goalkeeper-only events. Compared with
    it are the Pass 1 ``cap_color_hint`` and the color the OCR resolver observed on the
    tracklet (``observed_cap_color``). The per-tile colors additionally expose a mixed or
    opponent-colored sheet that the model summarized as no color at all.
    """
    hint_mismatch = _has_hint_mismatch(candidate.cap_color_hint, tracked_team_hint)
    observed_mismatch = cap_color_rejected(
        observed_cap_color, tile_cap_colors, tracked_team_hint, opponent_cap_color
    )
    if not (hint_mismatch or observed_mismatch):
        return outcome
    reasons = list(outcome.review_reasons)
    gates = dict(outcome.gate_outcomes)
    if hint_mismatch and REVIEW_CAP_COLOR_HINT_MISMATCH not in reasons:
        reasons.append(REVIEW_CAP_COLOR_HINT_MISMATCH)
    if observed_mismatch:
        gates[REVIEW_OCR_CAP_COLOR_MISMATCH] = True
        if REVIEW_OCR_CAP_COLOR_MISMATCH not in reasons:
            reasons.append(REVIEW_OCR_CAP_COLOR_MISMATCH)
    return LineupMatchOutcome(
        match_lineup_id=None,
        resolved_cap_number=None,
        cap_confidence=outcome.cap_confidence,
        candidate_lineup_ids=outcome.candidate_lineup_ids,
        needs_review=True,
        review_reasons=reasons,
        gate_outcomes=gates,
    )


def _normalize_cap_color_hint(value: str | None) -> str:
    return " ".join(re.sub(r"[-_]+", " ", (value or "").strip().lower()).split())


def _has_hint_mismatch(candidate_hint: str | None, tracked_team_hint: str | None) -> bool:
    candidate_color = _normalize_cap_color_hint(candidate_hint)
    tracked_color = _normalize_cap_color_hint(tracked_team_hint)
    return bool(candidate_color and tracked_color and candidate_color != tracked_color)
