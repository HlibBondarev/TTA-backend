"""Offline replay of the goal-stoppage cross-check and the verifier clip budget (#181).

The replay applies :func:`cross_check_goal_stoppages` (the same rule as the pipeline) to a
draft's goals. The stoppage judgements come from the run's ``verifier/verdicts.json`` when a debug
directory is given. Older drafts (such as v3) have no verdict artifact, so the judgements are
rebuilt from the draft instead:

* kept ``StoppageStart`` / ``StoppageEnd`` anchors are confirmed judgements;
* ``Verifier dropped anchor <type> at <t>s`` warnings are rejections. Their confidence was not
  recorded, so it is the explicit ``assumed_drop_confidence`` and is reported in the summary;
* ``Removed unpaired StoppageStart at <t>s ... superseded`` warnings are starts the verifier kept
  but a later pruning removed.

Without ground truth the replay only reports what it changed; with ground truth every draft goal
is matched (either polarity, within the tolerance) to a labelled goal, so the summary tells which
false goals were removed and whether a real goal was lost. The returned draft is a copy: the input
is never modified.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Sequence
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
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pipeline.budget_scaling import scale_job_limits
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import (
    STOPPAGE_REASON_NOT_CLOCK_STOPPING,
    SportProfile,
    StoppageClockRule,
)
from video_analyzer.verifier.clip_budget import ClipBudgetEstimate, estimate_clip_budget
from video_analyzer.verifier.goal_stoppage import (
    GoalStoppageCheck,
    StoppageJudgement,
    cross_check_goal_stoppages,
    is_stoppage_reason_rejected,
    stoppage_judgement,
)
from video_analyzer.verifier.models import GOAL_WITHOUT_STOPPAGE_REASON

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import VerdictsArtifact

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
# Events the verifier received but that left the draft: dropped by a verdict, or a goal the
# goal-stoppage cross-check removed after event verification.
_DROPPED_EVENT = re.compile(
    r"^(?:Verifier dropped (?:opponent-team )?event|"
    + re.escape(GOAL_WITHOUT_STOPPAGE_REASON)
    + r": dropped goal) '[^']*' at (-?\d+(?:\.\d+)?)s"
)
_STOPPAGE_TYPES = frozenset({TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END})
_VERDICT_STATUS = "verdict"
_DROP_VERDICT = "drop"
_EVENTS_KEY = "events"
_TIME_KEY = "videoTimeSec"
# Definition id of a dropped event whose window is the profile default (never in a catalog).
_UNKNOWN_DEFINITION_ID = UUID(int=0)


@dataclass(frozen=True, slots=True)
class ReplayedGoal:
    """One draft goal and what the cross-check did to it."""

    video_time_sec: float
    event_definition_id: UUID
    action: str
    rejected_anchor: str | None = None
    debug_id: str | None = None
    real_goal: bool | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "videoTimeSec": self.video_time_sec,
            "eventDefinitionId": str(self.event_definition_id),
            "action": self.action,
            "rejectedAnchor": self.rejected_anchor,
            "debugId": self.debug_id,
            "realGoal": self.real_goal,
        }


@dataclass(slots=True)
class GoalStoppageReplay:
    """Cross-checked draft copy plus the before/after goal counts."""

    draft: dict[str, Any]
    source: str
    assumed_drop_confidence: float | None
    goals: list[ReplayedGoal] = field(default_factory=list)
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
) -> GoalStoppageReplay:
    """Cross-check a copy of ``draft``'s goals against their stoppage judgements.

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
    replay = GoalStoppageReplay(draft=replayed, source=source, assumed_drop_confidence=assumed)
    replay.goals = _replayed_goals(items, events, check, profile, truth, tolerance_sec)
    _apply_to_draft(replayed, items, events, check)
    return replay


def artifact_judgements(
    verdicts: VerdictsArtifact, stoppage_clock_rule: StoppageClockRule | None = None
) -> list[StoppageJudgement]:
    """Judgements of every submitted stoppage anchor in ``verdicts.json``.

    Anchors without a verdict are kept as unjudged pairing barriers, and a non-clock-stopping
    ``stoppageReason`` rejects a ``StoppageStart`` like a ``drop``, as in the pipeline.
    """
    judgements: list[StoppageJudgement] = []
    for record in verdicts.verdicts:
        anchor_type = _stoppage_type(record.label) if record.item_kind == "anchor" else None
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
    diagnostics = draft.get("diagnostics")
    warnings = diagnostics.get("warnings", []) if isinstance(diagnostics, dict) else []
    return [warning for warning in warnings if isinstance(warning, str)]


# ------------------------------------------------------------------ goals and ground truth


def _replayed_goals(
    items: Sequence[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    check: GoalStoppageCheck,
    profile: SportProfile,
    truth: FullMatchGroundTruth | None,
    tolerance_sec: float,
) -> list[ReplayedGoal]:
    decisions = {id(decision.goal): decision for decision in check.decisions}
    debug_ids = _debug_ids(truth)
    truth_goals = _truth_goal_times(truth, profile)
    goals: list[ReplayedGoal] = []
    for item, event in zip(items, events, strict=True):
        if event.definition.event_definition_id not in profile.goal_event_ids:
            continue
        decision = decisions.get(id(event))
        action = ACTION_KEPT
        if decision is not None:
            action = ACTION_DROPPED if decision.dropped else ACTION_FLAGGED
        rejected = None
        if decision is not None:
            rejected = (
                f"{decision.rejected.anchor_type.value} at {decision.rejected.video_time_sec}s"
            )
        goals.append(
            ReplayedGoal(
                video_time_sec=event.video_time_sec,
                event_definition_id=event.definition.event_definition_id,
                action=action,
                rejected_anchor=rejected,
                debug_id=debug_ids.get(str(item.get("id"))),
                real_goal=_is_real_goal(event.video_time_sec, truth_goals, tolerance_sec),
            )
        )
    return goals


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


def _apply_to_draft(
    draft: dict[str, Any],
    items: list[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    check: GoalStoppageCheck,
) -> None:
    """Remove dropped goals from the draft copy and flag the goals sent to review."""
    dropped = {id(goal) for goal in check.dropped}
    flagged = {id(goal) for goal in check.flagged}
    kept: list[dict[str, Any]] = []
    for item, event in zip(items, events, strict=True):
        if id(event) in dropped:
            continue
        if id(event) in flagged:
            item["needsReview"] = True
            reasons = item.setdefault("reviewReasons", [])
            if GOAL_WITHOUT_STOPPAGE_REASON not in reasons:
                reasons.append(GOAL_WITHOUT_STOPPAGE_REASON)
        kept.append(item)
    draft[_EVENTS_KEY] = kept


# ------------------------------------------------------------------ clip budget


def replay_clip_budget(
    draft: dict[str, Any], profile: SportProfile, settings: Settings | None = None
) -> tuple[ClipBudgetEstimate, float | None]:
    """Estimate the verifier clip budget for the candidates the draft's verifier received.

    The candidates are the draft's events and anchors plus every event and anchor the verifier
    dropped, and every goal the goal-stoppage cross-check removed (from the warnings). A dropped
    event's definition is not recorded, so it is given the longest event clip window of the
    profile (a conservative upper bound).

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
    anchors: list[Pass1AnchorCandidate] = []
    for warning in _warnings(draft):
        if match := _DROPPED_ANCHOR.match(warning):
            anchor_type = TimeAnchorType(match.group(1))
            anchors.append(Pass1AnchorCandidate(float(match.group(2)), 1, anchor_type, 0.0))
        elif match := _NON_CLOCK_STOPPING_START.match(warning) or _SUPERSEDED_START.match(warning):
            anchors.append(
                Pass1AnchorCandidate(float(match.group(1)), 1, TimeAnchorType.STOPPAGE_START, 0.0)
            )
    return anchors


def _verifier_model(draft: dict[str, Any]) -> str | None:
    metadata = draft.get("modelMetadata")
    model = metadata.get("verifierModel") if isinstance(metadata, dict) else None
    return model if isinstance(model, str) and model else None
