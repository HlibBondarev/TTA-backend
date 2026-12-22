"""Two-phase clip verification: anchors, then events with period-correct orientation (#181).

1. The anchors are verified first (kept, dropped or re-timed).
2. The verified anchors are segmented into periods (#175) so every event can be told the
   resolved defended side of its own period (#176) instead of a per-chunk Pass 1 guess.
3. The events are verified with that orientation.
4. Goals whose own stoppage the anchor phase rejected are dropped or sent to review
   (goal-stoppage cross-check, ``GOAL_WITHOUT_STOPPAGE``).
4b. Goals that were dropped or relabeled to a non-goal lose their own ``goal``-reason stoppage
   pair (rejected-goal cascade, #212, ``REJECTED_GOAL_STOPPAGE_DROPPED``); no other stoppage is
   touched, and rejected goals are never back-tracked.
5. Verified near-duplicates are suppressed (#203, ``DUPLICATE_SUPPRESSED``), so a re-detected
   goal can never invalidate the back-tracking of the real one.
6. Every surviving goal gets one back-tracking clip asking which tracked-team action caused it
   (#182); the answer confirms an existing candidate or creates one for the #178 linker.

Each phase fails open on its own: a crash keeps that phase's candidates, flagged ``UNVERIFIED``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import current_job_scope
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.pass1.deduplicator import DeduplicationResult
from video_analyzer.pass1.models import (
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.orientation import annotate_events
from video_analyzer.pipeline.orientation_stage import OrientationResolution, OrientationStage
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.verifier.apply import mark_anchor_unverified, mark_event_unverified
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.clip_budget import (
    ClipBudgetEstimate,
    estimate_backtrack_budget,
    estimate_clip_budget,
)
from video_analyzer.verifier.duplicate_suppression import suppress_duplicates
from video_analyzer.verifier.goal_backtrack import apply_goal_causes, build_backtrack_requests
from video_analyzer.verifier.goal_stoppage import (
    cascade_rejected_goal_stoppages,
    cross_check_goal_stoppages,
    judgements_from_records,
)
from video_analyzer.verifier.models import VerdictRecord, VerificationResult

logger = logging.getLogger(__name__)

CLIP_BUDGET_EXCEEDED: str = "VERIFIER_CLIP_BUDGET_EXCEEDED"
GOAL_BACKTRACK_BUDGET_EXCEEDED: str = "GOAL_BACKTRACK_BUDGET_EXCEEDED"


@dataclass(frozen=True, slots=True)
class VerificationJob:
    """Everything one verification run needs."""

    analysis: AnalysisContext
    dedup: DeduplicationResult
    anchors: Sequence[Pass1AnchorCandidate]
    mezzanine_path: Path
    work_dir: Path
    period_rules: PeriodRules
    duration_sec: float
    max_candidates: int | None = None
    cancel_event: threading.Event | None = None


@dataclass(frozen=True, slots=True)
class _Phase:
    """Candidates of one verification phase."""

    events: Sequence[Pass1EventCandidate] = ()
    anchors: Sequence[Pass1AnchorCandidate] = ()
    conflict_groups: Sequence[LabelConflictGroup] = ()
    max_candidates: int | None = None


class VerificationStage:
    """Runs the verifier in two phases and applies the goal-stoppage cross-check."""

    def __init__(self, verifier: BaseEventVerifier | None, settings: Settings) -> None:
        self._verifier = verifier
        self._settings = settings

    @property
    def enabled(self) -> bool:
        return self._verifier is not None

    def run(self, job: VerificationJob, resolution: OrientationResolution) -> VerificationResult:
        """Verify anchors, place events in periods, verify events, cross-check goals."""
        events = list(job.dedup.candidates)
        if self._verifier is None or not (events or job.anchors):
            return VerificationResult(events=events, anchors=list(job.anchors))
        cap = self.resolved_max_candidates(job)
        budget_warnings = self._log_clip_budget(job, cap)
        anchor_phase = self._verify(job, _Phase(anchors=job.anchors, max_candidates=cap))
        self._annotate_events(job, resolution, anchor_phase.anchors)
        event_phase = self._verify_events(job, events, cap)
        merged = merge_phases(anchor_phase, event_phase)
        merged.warnings[:0] = budget_warnings
        self._cross_check_goals(job.analysis, merged, anchor_phase)
        self._cascade_rejected_goals(job.analysis, merged)
        self._suppress_duplicates(job, merged)
        self._backtrack_goals(job, merged)
        return merged

    # ------------------------------------------------------------------ phases

    def _verify(self, job: VerificationJob, phase: _Phase) -> VerificationResult:
        """Run one phase; any non-cancellation failure keeps its candidates, flagged."""
        assert self._verifier is not None
        if not (phase.events or phase.anchors):
            return VerificationResult(events=list(phase.events), anchors=list(phase.anchors))
        try:
            return self._verifier.verify(
                context=job.analysis,
                events=phase.events,
                anchors=phase.anchors,
                mezzanine_path=job.mezzanine_path,
                work_dir=job.work_dir,
                conflict_groups=phase.conflict_groups,
                cancel_event=job.cancel_event,
                max_candidates=phase.max_candidates,
                duration_sec=job.duration_sec,
            )
        except FFmpegCancelledError:
            raise
        except Exception as exc:
            logger.warning("Candidate verification failed; keeping candidates unverified: %s", exc)
            return _failed_open(phase, f"Candidate verification failed open: {exc}")

    def _verify_events(
        self, job: VerificationJob, events: list[Pass1EventCandidate], cap: int
    ) -> VerificationResult:
        """Verify the events with what is left of the candidate cap after the anchors."""
        remaining = cap - min(len(job.anchors), cap)
        phase = _Phase(
            events=events, conflict_groups=job.dedup.conflict_groups, max_candidates=remaining
        )
        if remaining <= 0 and events:
            return _failed_open(
                phase,
                f"Verifier skipped {len(events)} candidate(s) above VERIFIER_MAX_CANDIDATES="
                f"{cap}; they stay UNVERIFIED.",
            )
        return self._verify(job, phase)

    @staticmethod
    def _annotate_events(
        job: VerificationJob,
        resolution: OrientationResolution,
        verified_anchors: Sequence[Pass1AnchorCandidate],
    ) -> None:
        """Tell each event the resolved side of its period, placed on the verified anchors."""
        sides = OrientationStage.event_verifier_sides(
            resolution, verified_anchors, job.dedup.candidates, job.period_rules, job.duration_sec
        )
        if sides is not None:
            annotate_events(job.dedup.candidates, resolution.orientation, sides)

    # ------------------------------------------------------------------ budget and goals

    def resolved_max_candidates(self, job: VerificationJob) -> int:
        """The one candidate cap shared by both phases and the budget estimate.

        The job's cap wins; otherwise the verifier's configured cap, then the settings.
        """
        configured = None if self._verifier is None else self._verifier.max_candidates
        for cap in (job.max_candidates, configured):
            if cap is not None:
                return max(1, cap)
        return max(1, self._settings.verifier_max_candidates)

    def _log_clip_budget(self, job: VerificationJob, cap: int) -> list[str]:
        estimate = self.estimate_clip_budget(job, cap)
        remaining = _remaining_budget_usd()
        logger.info(estimate.describe(remaining))
        if estimate.fits(remaining):
            return []
        return [f"{CLIP_BUDGET_EXCEEDED}: {estimate.describe(remaining)}"]

    def estimate_clip_budget(
        self, job: VerificationJob, cap: int | None = None
    ) -> ClipBudgetEstimate:
        """Clip seconds, tokens and cost the verifier is expected to spend on ``job``."""
        settings = self._settings
        return estimate_clip_budget(
            job.analysis.profile,
            job.dedup.candidates,
            job.anchors,
            max_candidates=self.resolved_max_candidates(job) if cap is None else cap,
            batch_size=settings.verifier_batch_size,
            model_name=settings.gemini_verifier_model,
            pricing_table=settings.resolved_gemini_model_pricing,
            duration_sec=job.duration_sec,
            fast_model_name=settings.resolved_verifier_fast_model,
            conflict_groups=job.dedup.conflict_groups,
        )

    @staticmethod
    def _cross_check_goals(
        analysis: AnalysisContext, merged: VerificationResult, anchor_phase: VerificationResult
    ) -> None:
        check = cross_check_goal_stoppages(
            merged.events,
            judgements_from_records(anchor_phase.verdicts, analysis.profile.stoppage_clock_rule),
            analysis.profile,
        )
        merged.events = check.events
        merged.warnings.extend(check.warnings)
        _mark_not_survived(merged.verdicts, check.dropped)

    @staticmethod
    def _cascade_rejected_goals(analysis: AnalysisContext, merged: VerificationResult) -> None:
        """Drop the own ``goal``-reason stoppage pair of every rejected goal (#212)."""
        cascade = cascade_rejected_goal_stoppages(
            merged.verdicts, merged.events, merged.anchors, analysis.profile
        )
        merged.anchors = cascade.anchors
        merged.warnings.extend(cascade.warnings)
        _mark_not_survived(merged.verdicts, cascade.removed)

    @staticmethod
    def _suppress_duplicates(job: VerificationJob, merged: VerificationResult) -> None:
        """Remove verified near-duplicates (#203) before any goal is back-tracked or linked."""
        suppression = suppress_duplicates(
            merged.events, job.dedup.conflict_groups, job.analysis.profile
        )
        merged.events = suppression.events
        merged.warnings.extend(suppression.warnings)
        _mark_not_survived(merged.verdicts, suppression.removed)

    def _backtrack_goals(self, job: VerificationJob, merged: VerificationResult) -> None:
        """Ask which tracked-team action caused each surviving goal (#182); fails open.

        Skipped, with a warning, when the estimated cost does not fit the remaining budget.
        """
        assert self._verifier is not None
        analysis = job.analysis
        requests = build_backtrack_requests(analysis.profile, analysis.event_catalog, merged.events)
        estimate = estimate_backtrack_budget(
            analysis.profile,
            len(requests),
            batch_size=self._settings.verifier_batch_size,
            model_name=self._settings.gemini_verifier_model,
            pricing_table=self._settings.resolved_gemini_model_pricing,
        )
        if estimate is None:
            return
        remaining = _remaining_budget_usd()
        logger.info(estimate.describe(remaining))
        if not estimate.fits(remaining):
            merged.warnings.append(
                f"{GOAL_BACKTRACK_BUDGET_EXCEEDED}: {estimate.describe(remaining)}"
            )
            return
        try:
            response = self._verifier.backtrack_goals(
                analysis, requests, job.mezzanine_path, job.work_dir, job.cancel_event
            )
        except FFmpegCancelledError:
            raise
        except Exception as exc:
            logger.warning("Goal back-tracking failed; no cause was added: %s", exc)
            merged.warnings.append(f"Goal back-tracking failed open: {exc}")
            return
        result = apply_goal_causes(
            requests,
            response.verdicts,
            merged.events,
            analysis.profile,
            analysis.tracked_cap_color_hint,
        )
        merged.events = result.events
        merged.usages.extend(response.usages)
        merged.warnings.extend([*response.warnings, *result.warnings])
        merged.goal_causes = result.outcomes
        merged.goal_cause_candidates = result.created


def merge_phases(
    anchor_phase: VerificationResult, event_phase: VerificationResult
) -> VerificationResult:
    """One result for both phases; event item ids continue after the anchor item ids."""
    offset = max((record.item_id for record in anchor_phase.verdicts), default=0)
    for record in event_phase.verdicts:
        record.item_id += offset
    return VerificationResult(
        events=list(event_phase.events),
        anchors=list(anchor_phase.anchors),
        usages=[*anchor_phase.usages, *event_phase.usages],
        warnings=[*anchor_phase.warnings, *event_phase.warnings],
        verdicts=[*anchor_phase.verdicts, *event_phase.verdicts],
    )


def _mark_not_survived(records: Sequence[VerdictRecord], removed: Iterable[object]) -> None:
    """Mark the verdict records of candidates removed after their verdict as not surviving."""
    removed_ids = {id(item) for item in removed}
    for record in records:
        if record.subject_object_id in removed_ids:
            record.survived = False


def _failed_open(phase: _Phase, warning: str) -> VerificationResult:
    for event in phase.events:
        mark_event_unverified(event)
    for anchor in phase.anchors:
        mark_anchor_unverified(anchor)
    return VerificationResult(
        events=list(phase.events), anchors=list(phase.anchors), warnings=[warning]
    )


def _remaining_budget_usd() -> float | None:
    scope = current_job_scope()
    if scope is None or scope.budget.max_cost_usd is None:
        return None
    return max(0.0, scope.budget.max_cost_usd - scope.budget.estimated_cost_usd)
