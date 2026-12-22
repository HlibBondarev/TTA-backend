"""Offline replay of the goal-stoppage checks and the verifier clip budget (#181, #233, #236).

The replay applies :func:`cross_check_goal_stoppages` (the same rule as the pipeline) to a
draft's goals. The stoppage judgements come from the run's ``verifier/verdicts.json`` when a debug
directory is given. Older drafts (such as v3) have no verdict artifact, so the judgements are
rebuilt from the draft instead:

* kept ``StoppageStart`` / ``StoppageEnd`` anchors are confirmed judgements;
* ``Verifier dropped anchor <type> at <t>s`` warnings are rejections. Their confidence was not
  recorded, so it is the explicit ``assumed_drop_confidence`` and is reported in the summary;
* ``Removed unpaired StoppageStart at <t>s ... superseded`` warnings are starts the verifier kept
  but a later pruning removed.

The goals that pass are then checked against the refined anchors with
:func:`reconcile_post_refinement_goals`, again the pipeline's own rule. The draft's anchors are the
surviving ones; the stoppages the refinement dropped come from its ``STOPPAGE_TOO_SHORT`` warnings.
A draft does not carry ``stoppage_reason``, so it is read back from the verdicts: without them no
``goal``-reason stoppage of a dropped goal can be recognized and its anchors stay. The verdicts also
tell which stoppage ends the verifier confirmed, and only those let this check drop a goal. Without
verdicts no end counts as confirmed, so the check only sends goals to review. Finally the optional
final score is compared, the events are sorted by time and, when a goal or an anchor was removed,
``isLeadToGoal`` is linked again as in the pipeline.

Without ground truth the replay only reports what it changed; with ground truth every draft goal
is matched (either polarity, within the tolerance) to a labelled goal, so the summary tells which
false goals were removed and whether a real goal was lost. The returned draft is a copy: the input
is never modified.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any
from uuid import UUID

from video_analyzer.config import Settings
from video_analyzer.eval.period_replay import (
    draft_anchor_candidates,
    draft_event_candidate,
    validate_draft,
)
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.goal_linker import GoalLinkRules, link_goals
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.stoppage_plausibility import STOPPAGE_TOO_SHORT
from video_analyzer.pipeline.budget_scaling import scale_job_limits
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import FinalScoreHint
from video_analyzer.sport.profile import (
    STOPPAGE_REASON_NOT_CLOCK_STOPPING,
    SportProfile,
    StoppageClockRule,
)
from video_analyzer.verifier.clip_budget import ClipBudgetEstimate, estimate_clip_budget
from video_analyzer.verifier.goal_stoppage import (
    GoalStoppageCheck,
    PostRefinementGoalCheck,
    StoppageJudgement,
    check_final_score,
    cross_check_goal_stoppages,
    is_stoppage_reason_rejected,
    reconcile_post_refinement_goals,
    stoppage_judgement,
)
from video_analyzer.verifier.models import (
    FINAL_SCORE_MISMATCH_REASON,
    GOAL_WITHOUT_STOPPAGE_REASON,
    REJECTED_GOAL_STOPPAGE_DROPPED,
    VerdictKind,
)

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import VerdictArtifactRecord, VerdictsArtifact

DEFAULT_ASSUMED_DROP_CONFIDENCE: float = 1.0
SOURCE_VERDICTS: str = "verdicts"
SOURCE_DRAFT_WARNINGS: str = "draft_warnings"
# The replay never reads the run's .env: limits, batch size and pricing are the defaults.
DEFAULT_SETTINGS_SOURCE: str = "defaults"
ACTION_KEPT: str = "kept"
ACTION_DROPPED: str = "dropped"
ACTION_FLAGGED: str = "flagged"
_DROPPED_ANCHOR = re.compile(
    r"^Verifier dropped anchor (StoppageStart|StoppageEnd|PeriodStart|PeriodEnd) at "
    r"(-?\d+(?:\.\d+)?)s"
)
# A StoppageStart dropped for a non-clock-stopping verifier reason, even on a keep verdict (#211).
_NON_CLOCK_STOPPING_START = re.compile(
    "^"
    + re.escape(STOPPAGE_REASON_NOT_CLOCK_STOPPING)
    + r": dropped StoppageStart at (-?\d+(?:\.\d+)?)s"
)
_SUPERSEDED_START = re.compile(
    r"^Removed unpaired StoppageStart at (-?\d+(?:\.\d+)?)s .*superseded by a later start"
)
# A stoppage anchor removed together with its rejected goal (#212, #236).
_CASCADED_ANCHOR = re.compile(
    "^"
    + re.escape(REJECTED_GOAL_STOPPAGE_DROPPED)
    + r": dropped (StoppageStart|StoppageEnd) at (-?\d+(?:\.\d+)?)s"
)
# A stoppage pair the anchor refinement dropped as implausibly short (#177).
_TOO_SHORT_STOPPAGE = re.compile(
    "^"
    + re.escape(STOPPAGE_TOO_SHORT)
    + r": dropped stoppage (-?\d+(?:\.\d+)?)s-(-?\d+(?:\.\d+)?)s \(period (\d+)\)"
)
# Events the verifier received but that left the draft: dropped by a verdict, or a goal that the
# goal-stoppage cross-check or the post-refinement check removed after event verification.
_DROPPED_EVENT = re.compile(
    r"^(?:Verifier dropped (?:opponent-team )?event|"
    + re.escape(GOAL_WITHOUT_STOPPAGE_REASON)
    + r": dropped goal) '[^']*' at (-?\d+(?:\.\d+)?)s"
)
_STOPPAGE_TYPES = frozenset({TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END})
_VERDICT_STATUS = "verdict"
_DROP_VERDICT = "drop"
_ANCHOR_ITEM = "anchor"
_EVENTS_KEY = "events"
_ANCHORS_KEY = "timeAnchors"
_DIAGNOSTICS_KEY = "diagnostics"
_WARNINGS_KEY = "warnings"
_TIME_KEY = "videoTimeSec"
_PERIOD_KEY = "periodNumber"
_LEAD_TO_GOAL_KEY = "isLeadToGoal"
_TIME_DECIMALS = 3
# Definition id of a dropped event whose window is the profile default (never in a catalog).
_UNKNOWN_DEFINITION_ID = UUID(int=0)


@dataclass(frozen=True, slots=True)
class ReplayedGoal:
    """One draft goal and what the replayed checks did to it.

    ``rejected_anchor`` is set by the verifier cross-check only; ``reasons`` lists the reason of
    every check that dropped or flagged the goal.
    """

    video_time_sec: float
    event_definition_id: UUID
    action: str
    rejected_anchor: str | None = None
    debug_id: str | None = None
    real_goal: bool | None = None
    reasons: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "videoTimeSec": self.video_time_sec,
            "eventDefinitionId": str(self.event_definition_id),
            "action": self.action,
            "rejectedAnchor": self.rejected_anchor,
            "debugId": self.debug_id,
            "realGoal": self.real_goal,
            "reasons": list(self.reasons),
        }


@dataclass(slots=True)
class GoalStoppageReplay:
    """Checked draft copy plus the before/after goal counts.

    ``warnings`` holds the warnings of the replayed checks, also added to the draft copy.
    """

    draft: dict[str, Any]
    source: str
    assumed_drop_confidence: float | None
    goals: list[ReplayedGoal] = field(default_factory=list)
    removed_anchors: list[Pass1AnchorCandidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    clip_budget: ClipBudgetEstimate | None = None
    budget_limit_usd: float | None = None

    def _count(self, *, after: bool, real: bool | None) -> int:
        return sum(
            1
            for goal in self.goals
            if goal.real_goal is real and not (after and goal.action == ACTION_DROPPED)
        )

    @property
    def scored(self) -> bool:
        return any(goal.real_goal is not None for goal in self.goals)

    def to_dict(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "judgementSource": self.source,
            "assumedDropConfidence": self.assumed_drop_confidence,
            "goals": [goal.to_dict() for goal in self.goals],
            "dropped": sum(1 for goal in self.goals if goal.action == ACTION_DROPPED),
            "flagged": sum(1 for goal in self.goals if goal.action == ACTION_FLAGGED),
            "removedAnchors": [
                {
                    "type": anchor.type.value,
                    _TIME_KEY: anchor.video_time_sec,
                    _PERIOD_KEY: anchor.period_number,
                }
                for anchor in self.removed_anchors
            ],
            "warnings": list(self.warnings),
        }
        if self.scored:
            summary["groundTruth"] = {
                "realGoalsBefore": self._count(after=False, real=True),
                "realGoalsAfter": self._count(after=True, real=True),
                "falseGoalsBefore": self._count(after=False, real=False),
                "falseGoalsAfter": self._count(after=True, real=False),
            }
        if self.clip_budget is not None:
            summary["clipBudget"] = {
                "anchors": self.clip_budget.anchor_count,
                "events": self.clip_budget.event_count,
                "calls": self.clip_budget.call_count,
                "clipSec": self.clip_budget.clip_sec,
                "baselineClipSec": self.clip_budget.baseline_clip_sec,
                "promptTokens": self.clip_budget.prompt_tokens,
                "outputTokens": self.clip_budget.output_tokens,
                "estimatedCostUsd": self.clip_budget.cost_usd,
                # Offline: the run's settings are not known, so the budget is the default one.
                "settingsSource": DEFAULT_SETTINGS_SOURCE,
                "defaultBudgetRemainingUsd": self.budget_limit_usd,
                "fitsDefaultBudget": self.clip_budget.fits(self.budget_limit_usd),
            }
        return summary


def replay_goal_stoppages(
    draft: dict[str, Any],
    profile: SportProfile,
    *,
    verdicts: VerdictsArtifact | None = None,
    truth: FullMatchGroundTruth | None = None,
    tolerance_sec: float = 5.0,
    assumed_drop_confidence: float = DEFAULT_ASSUMED_DROP_CONFIDENCE,
    final_score: FinalScoreHint | None = None,
) -> GoalStoppageReplay:
    """Apply the goal-stoppage checks to a copy of ``draft`` and sort its events by time.

    Args:
        draft: A ``VideoAnalysisDraft`` JSON payload (left unchanged).
        profile: Sport profile holding the goal-stoppage rules.
        verdicts: The run's verifier verdicts: stoppage judgements, stoppage reasons and which
            stoppage anchors were confirmed.
        truth: Full-match ground truth used to score the goals.
        tolerance_sec: Time tolerance against ``truth``.
        assumed_drop_confidence: Confidence of the drops rebuilt from draft warnings.
        final_score: Known final score; ``None`` skips the final-score check.

    Returns:
        The updated draft copy and what the checks did to each goal.

    Raises:
        ValueError: When ``draft`` is not draft-shaped, or the assumed confidence is not in
            ``[0, 1]``.
    """
    validate_draft(draft)
    if not 0.0 <= assumed_drop_confidence <= 1.0:
        raise ValueError("the assumed drop confidence must be between 0 and 1.")
    replayed = copy.deepcopy(draft)
    items: list[dict[str, Any]] = replayed.get(_EVENTS_KEY, [])
    events = [draft_event_candidate(item) for item in items]
    if verdicts is not None:
        judgements = artifact_judgements(verdicts, profile.stoppage_clock_rule)
        source, assumed = SOURCE_VERDICTS, None
    else:
        judgements = draft_judgements(replayed, assumed_drop_confidence)
        source, assumed = SOURCE_DRAFT_WARNINGS, assumed_drop_confidence
    check = cross_check_goal_stoppages(events, judgements, profile)
    anchors = draft_anchor_candidates(replayed)
    _restore_stoppage_reasons(anchors, verdicts)
    _restore_verification(anchors, verdicts)
    refined = reconcile_post_refinement_goals(
        check.events, anchors, too_short_stoppages(replayed, verdicts), profile
    )
    score_warnings = (
        check_final_score(refined.events, final_score, profile) if final_score is not None else []
    )
    outcomes = _goal_outcomes(events, check, refined, score_mismatch=bool(score_warnings))
    replay = GoalStoppageReplay(
        draft=replayed,
        source=source,
        assumed_drop_confidence=assumed,
        removed_anchors=refined.removed_anchors,
        warnings=[*check.warnings, *refined.warnings, *score_warnings],
    )
    replay.goals = _replayed_goals(items, events, outcomes, profile, truth, tolerance_sec)
    _apply_events(replayed, items, events, outcomes, profile)
    _remove_anchors(replayed, anchors, refined.removed_anchors)
    if refined.removed_anchors or len(refined.events) < len(events):
        _relink_goals(items, events, outcomes, refined.anchors, profile)
    _add_warnings(replayed, replay.warnings)
    return replay


def too_short_stoppages(
    draft: dict[str, Any], verdicts: VerdictsArtifact | None = None
) -> list[Pass1AnchorCandidate]:
    """Stoppage pairs the anchor refinement dropped, rebuilt from the draft's warnings.

    ``verified`` comes from ``verdicts``; without them it stays False.
    """
    anchors: list[Pass1AnchorCandidate] = []
    for warning in _warnings(draft):
        if match := _TOO_SHORT_STOPPAGE.match(warning):
            start_sec, end_sec, period = match.groups()
            anchors += [
                Pass1AnchorCandidate(float(time_sec), int(period), anchor_type, 0.0)
                for time_sec, anchor_type in (
                    (start_sec, TimeAnchorType.STOPPAGE_START),
                    (end_sec, TimeAnchorType.STOPPAGE_END),
                )
            ]
    _restore_verification(anchors, verdicts)
    return anchors


def _restore_verification(
    anchors: Sequence[Pass1AnchorCandidate], verdicts: VerdictsArtifact | None
) -> None:
    """Set ``verified`` of every stoppage anchor to what it was in the pipeline.

    An anchor is matched to its verdict by type and final time; one without a verdict (missing,
    skipped, inferred or verifier disabled) is unverified. Without ``verdicts`` all of them are: the
    draft names its verifier model even when the verifier was disabled or failed open.
    """
    confirmed = {
        (record.label, _verdict_time_key(record))
        for record in (verdicts.verdicts if verdicts is not None else [])
        if record.item_kind == _ANCHOR_ITEM and record.survived and _is_confirmed(record)
    }
    for anchor in anchors:
        if anchor.type in _STOPPAGE_TYPES:
            anchor.verified = _anchor_key(anchor) in confirmed


def _anchor_key(anchor: Pass1AnchorCandidate) -> tuple[str, float]:
    return anchor.type.value, round(anchor.video_time_sec, _TIME_DECIMALS)


def _is_confirmed(record: VerdictArtifactRecord) -> bool:
    """True for a ``keep`` and for an accepted ``retime``, as in ``apply_anchor_verdict``.

    A rejected re-time is recorded as ``retime`` too, but an accepted one always moves the anchor.
    """
    if record.status != _VERDICT_STATUS:
        return False
    if record.verdict == VerdictKind.RETIME:
        return _verdict_time_key(record) > round(record.video_time_sec, _TIME_DECIMALS)
    return record.verdict == VerdictKind.KEEP


def _restore_stoppage_reasons(
    anchors: Sequence[Pass1AnchorCandidate], verdicts: VerdictsArtifact | None
) -> None:
    """Give each draft ``StoppageStart`` the reason of its verdict, matched by its final time."""
    if verdicts is None:
        return
    reasons = {
        _verdict_time_key(record): record.stoppage_reason
        for record in verdicts.verdicts
        if record.item_kind == _ANCHOR_ITEM
        and record.label == TimeAnchorType.STOPPAGE_START.value
        and record.survived
    }
    for anchor in anchors:
        if anchor.type == TimeAnchorType.STOPPAGE_START:
            anchor.stoppage_reason = reasons.get(round(anchor.video_time_sec, _TIME_DECIMALS))


def _verdict_time_key(record: VerdictArtifactRecord) -> float:
    final = record.final_video_time_sec
    return round(record.video_time_sec if final is None else final, _TIME_DECIMALS)


def artifact_judgements(
    verdicts: VerdictsArtifact, stoppage_clock_rule: StoppageClockRule | None = None
) -> list[StoppageJudgement]:
    """Judgements of every submitted stoppage anchor in ``verdicts.json``.

    Anchors without a verdict are kept as unjudged pairing barriers, and a non-clock-stopping
    ``stoppageReason`` rejects a ``StoppageStart`` like a ``drop``, as in the pipeline.
    """
    judgements: list[StoppageJudgement] = []
    for record in verdicts.verdicts:
        anchor_type = _stoppage_type(record.label) if record.item_kind == _ANCHOR_ITEM else None
        if anchor_type is None:
            continue
        judged = record.status == _VERDICT_STATUS and record.confidence is not None
        never_stops_clock = is_stoppage_reason_rejected(
            anchor_type, record.stoppage_reason, stoppage_clock_rule
        )
        judgements.append(
            stoppage_judgement(
                anchor_type,
                record.video_time_sec,
                rejected=record.verdict == _DROP_VERDICT or never_stops_clock,
                confidence=record.confidence if judged else None,
                never_stops_clock=never_stops_clock,
            )
        )
    return judgements


def draft_judgements(
    draft: dict[str, Any], assumed_drop_confidence: float
) -> list[StoppageJudgement]:
    """Judgements rebuilt from a draft's stoppage anchors and verifier warnings."""
    judgements = [
        StoppageJudgement(anchor.type, anchor.video_time_sec, False, anchor.confidence)
        for anchor in draft_anchor_candidates(draft)
        if anchor.type in _STOPPAGE_TYPES
    ]
    for warning in _warnings(draft):
        judgement = _warning_judgement(warning, assumed_drop_confidence)
        if judgement is not None:
            judgements.append(judgement)
    return judgements


def _warning_judgement(warning: str, assumed_drop_confidence: float) -> StoppageJudgement | None:
    if match := _DROPPED_ANCHOR.match(warning):
        anchor_type = _stoppage_type(match.group(1))
        if anchor_type is None:
            return None
        return StoppageJudgement(anchor_type, float(match.group(2)), True, assumed_drop_confidence)
    if match := _NON_CLOCK_STOPPING_START.match(warning):
        return StoppageJudgement(
            TimeAnchorType.STOPPAGE_START,
            float(match.group(1)),
            True,
            assumed_drop_confidence,
            never_stops_clock=True,
        )
    if match := _SUPERSEDED_START.match(warning):
        return StoppageJudgement(
            TimeAnchorType.STOPPAGE_START, float(match.group(1)), False, assumed_drop_confidence
        )
    return None


def _stoppage_type(label: str) -> TimeAnchorType | None:
    try:
        anchor_type = TimeAnchorType(label)
    except ValueError:
        return None
    return anchor_type if anchor_type in _STOPPAGE_TYPES else None


def _warnings(draft: dict[str, Any]) -> list[str]:
    diagnostics = draft.get(_DIAGNOSTICS_KEY)
    warnings = diagnostics.get(_WARNINGS_KEY, []) if isinstance(diagnostics, dict) else []
    return [warning for warning in warnings if isinstance(warning, str)]


# ------------------------------------------------------------------ goals and ground truth


@dataclass(slots=True)
class _GoalOutcome:
    """What every replayed check did to one goal."""

    dropped: bool = False
    rejected_anchor: str | None = None
    reasons: list[str] = field(default_factory=list)

    @property
    def action(self) -> str:
        if self.dropped:
            return ACTION_DROPPED
        return ACTION_FLAGGED if self.reasons else ACTION_KEPT


def _goal_outcomes(
    events: Sequence[Pass1EventCandidate],
    check: GoalStoppageCheck,
    refined: PostRefinementGoalCheck,
    *,
    score_mismatch: bool,
) -> dict[int, _GoalOutcome]:
    """Outcome of every event, keyed by ``id()`` (events no check touched are kept)."""
    outcomes = {id(event): _GoalOutcome() for event in events}
    for decision in check.decisions:
        outcome = outcomes[id(decision.goal)]
        rejected = decision.rejected
        outcome.dropped = decision.dropped
        outcome.rejected_anchor = f"{rejected.anchor_type.value} at {rejected.video_time_sec}s"
        outcome.reasons.append(GOAL_WITHOUT_STOPPAGE_REASON)
    for backing in refined.decisions:
        outcome = outcomes[id(backing.goal)]
        outcome.dropped = backing.dropped
        if backing.reason not in outcome.reasons:
            outcome.reasons.append(backing.reason)
    if score_mismatch:
        for event in refined.events:
            if FINAL_SCORE_MISMATCH_REASON in event.review_reasons:
                outcomes[id(event)].reasons.append(FINAL_SCORE_MISMATCH_REASON)
    return outcomes


def _replayed_goals(
    items: Sequence[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    outcomes: Mapping[int, _GoalOutcome],
    profile: SportProfile,
    truth: FullMatchGroundTruth | None,
    tolerance_sec: float,
) -> list[ReplayedGoal]:
    debug_ids = _debug_ids(truth)
    truth_goals = _truth_goal_times(truth, profile)
    goals: list[ReplayedGoal] = []
    for item, event in zip(items, events, strict=True):
        if event.definition.event_definition_id not in profile.goal_event_ids:
            continue
        outcome = outcomes[id(event)]
        goals.append(
            ReplayedGoal(
                video_time_sec=event.video_time_sec,
                event_definition_id=event.definition.event_definition_id,
                action=outcome.action,
                rejected_anchor=outcome.rejected_anchor,
                debug_id=debug_ids.get(str(item.get("id"))),
                real_goal=_is_real_goal(event.video_time_sec, truth_goals, tolerance_sec),
                reasons=tuple(outcome.reasons),
            )
        )
    return sorted(goals, key=lambda goal: goal.video_time_sec)


def _truth_goal_times(
    truth: FullMatchGroundTruth | None, profile: SportProfile
) -> list[float] | None:
    if truth is None:
        return None
    return [
        label.video_time_sec
        for label in truth.ground_truth_events
        if label.event_definition_id in profile.goal_event_ids
    ]


def _is_real_goal(
    time_sec: float, truth_goals: list[float] | None, tolerance: float
) -> bool | None:
    if truth_goals is None:
        return None
    return any(abs(time_sec - goal) <= tolerance for goal in truth_goals)


def _debug_ids(truth: FullMatchGroundTruth | None) -> dict[str, str]:
    if truth is None:
        return {}
    return {
        str(comparison.draft_event_id): comparison.debug_id
        for comparison in truth.v3_model_comparisons
        if comparison.debug_id
    }


def _apply_events(
    draft: dict[str, Any],
    items: list[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    outcomes: Mapping[int, _GoalOutcome],
    profile: SportProfile,
) -> None:
    """Remove dropped goals, write back every goal's review state and sort the draft's events."""
    kept: list[dict[str, Any]] = []
    for item, event in zip(items, events, strict=True):
        if outcomes[id(event)].dropped:
            continue
        if event.definition.event_definition_id in profile.goal_event_ids:
            item["needsReview"] = event.needs_review
            item["reviewReasons"] = list(event.review_reasons)
        kept.append(item)
    draft[_EVENTS_KEY] = sorted(kept, key=_chronological_key)


def _chronological_key(item: dict[str, Any]) -> tuple[float, int]:
    """Order of the pipeline's draft events: video time, then period."""
    return float(item[_TIME_KEY]), int(item.get(_PERIOD_KEY) or 1)


def _relink_goals(
    items: Sequence[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    outcomes: Mapping[int, _GoalOutcome],
    anchors: Sequence[Pass1AnchorCandidate],
    profile: SportProfile,
) -> None:
    """Re-derive ``isLeadToGoal`` of the kept events, so no cause points at a dropped goal."""
    kept = [
        (item, event)
        for item, event in zip(items, events, strict=True)
        if not outcomes[id(event)].dropped
    ]
    links = link_goals([event for _, event in kept], anchors, GoalLinkRules.for_profile(profile))
    causes = links.cause_indices()
    for index, (item, _) in enumerate(kept):
        item[_LEAD_TO_GOAL_KEY] = index in causes


def _remove_anchors(
    draft: dict[str, Any],
    anchors: Sequence[Pass1AnchorCandidate],
    removed: Sequence[Pass1AnchorCandidate],
) -> None:
    """Remove the draft copy's ``timeAnchors`` whose candidate (same position) was removed."""
    if not removed:
        return
    removed_ids = {id(anchor) for anchor in removed}
    draft[_ANCHORS_KEY] = [
        item
        for item, anchor in zip(draft[_ANCHORS_KEY], anchors, strict=True)
        if id(anchor) not in removed_ids
    ]


def _add_warnings(draft: dict[str, Any], warnings: Sequence[str]) -> None:
    """Append the new warnings to the draft copy; replaying its own output adds nothing."""
    known = _warnings(draft)
    added = [warning for warning in warnings if warning not in known]
    if added:
        diagnostics = draft.get(_DIAGNOSTICS_KEY) or {}
        draft[_DIAGNOSTICS_KEY] = {
            **diagnostics,
            _WARNINGS_KEY: [*(diagnostics.get(_WARNINGS_KEY) or []), *added],
        }


# ------------------------------------------------------------------ clip budget


def replay_clip_budget(
    draft: dict[str, Any], profile: SportProfile, settings: Settings | None = None
) -> tuple[ClipBudgetEstimate, float | None]:
    """Estimate the verifier clip budget for the candidates the draft's verifier received.

    The candidates are the draft's events and anchors plus every event and anchor the verifier
    dropped, and every goal the goal-stoppage checks removed (from the warnings). A dropped
    event's definition is not recorded, so it is given the longest event clip window of the
    profile (a conservative upper bound).

    A draft that names a ``verifierFastModel`` is priced per verifier tier. It does not record the
    label-conflict groups, so their members count as routine (fast tier) unless they are goals.

    Without ``settings`` the default settings are used (not the run's configuration), so the
    result is a default-settings scenario, labeled as such in the replay reports.

    Returns:
        The estimate and what is left of the scaled per-job cost budget once the draft's Pass 1
        spend is deducted, as when the verifier starts (``None``: unlimited).
    """
    validate_draft(draft)
    settings = settings or Settings.model_construct()
    duration = float((draft.get("videoMetadata") or {}).get("durationSec") or 0.0)
    limits = scale_job_limits(settings, duration)
    events = [draft_event_candidate(item) for item in draft.get(_EVENTS_KEY, [])]
    events += _dropped_events(draft, profile)
    anchors = draft_anchor_candidates(draft) + _dropped_anchors(draft)
    model = _verifier_model(draft) or settings.gemini_verifier_model
    estimate = estimate_clip_budget(
        profile,
        events,
        anchors,
        max_candidates=limits.verifier_max_candidates,
        batch_size=settings.verifier_batch_size,
        model_name=model,
        pricing_table=settings.resolved_gemini_model_pricing,
        duration_sec=duration or None,
        fast_model_name=_verifier_fast_model(draft),
    )
    if limits.max_cost_usd is None:
        return estimate, None
    return estimate, max(0.0, limits.max_cost_usd - _pass1_cost_usd(draft))


def _pass1_cost_usd(draft: dict[str, Any]) -> float:
    usage = (draft.get("diagnostics") or {}).get("geminiUsage") or {}
    cost = ((usage.get("pass1") or {}).get("estimatedCost") or {}).get("totalCostUsd")
    return float(cost) if isinstance(cost, int | float) else 0.0


def _dropped_events(draft: dict[str, Any], profile: SportProfile) -> list[Pass1EventCandidate]:
    """One candidate per dropped-event warning, with the profile's longest event window.

    The bound comes from the whole profile, never from the surviving events, so the count and
    the clip length of dropped events do not depend on what survived.
    """
    definition_id, _ = profile.longest_verifier_event_window()
    template = draft_event_candidate(
        {
            "eventDefinitionId": str(definition_id or _UNKNOWN_DEFINITION_ID),
            _TIME_KEY: 0.0,
        }
    )
    return [
        replace(template, video_time_sec=float(match.group(1)), review_reasons=[])
        for warning in _warnings(draft)
        if (match := _DROPPED_EVENT.match(warning))
    ]


def _dropped_anchors(draft: dict[str, Any]) -> list[Pass1AnchorCandidate]:
    """Anchors the verifier received that left the draft, rebuilt from the draft's warnings."""
    anchors = _cascaded_anchors(draft)
    for warning in _warnings(draft):
        if match := _DROPPED_ANCHOR.match(warning):
            anchor_type = TimeAnchorType(match.group(1))
            anchors.append(Pass1AnchorCandidate(float(match.group(2)), 1, anchor_type, 0.0))
        elif match := _NON_CLOCK_STOPPING_START.match(warning) or _SUPERSEDED_START.match(warning):
            anchors.append(
                Pass1AnchorCandidate(float(match.group(1)), 1, TimeAnchorType.STOPPAGE_START, 0.0)
            )
    return anchors


def _cascaded_anchors(draft: dict[str, Any]) -> list[Pass1AnchorCandidate]:
    """Stoppage anchors removed with their rejected goal, without any the draft still has."""
    present = {_anchor_key(anchor) for anchor in draft_anchor_candidates(draft)}
    removed = [
        Pass1AnchorCandidate(float(match.group(2)), 1, TimeAnchorType(match.group(1)), 0.0)
        for warning in _warnings(draft)
        if (match := _CASCADED_ANCHOR.match(warning))
    ]
    return [anchor for anchor in removed if _anchor_key(anchor) not in present]


def _verifier_model(draft: dict[str, Any]) -> str | None:
    return _metadata_model(draft, "verifierModel")


def _verifier_fast_model(draft: dict[str, Any]) -> str | None:
    """Fast verifier tier of the draft; ``None`` for a single model or a draft older than #265."""
    return _metadata_model(draft, "verifierFastModel")


def _metadata_model(draft: dict[str, Any], key: str) -> str | None:
    metadata = draft.get("modelMetadata")
    model = metadata.get(key) if isinstance(metadata, dict) else None
    return model if isinstance(model, str) and model else None
