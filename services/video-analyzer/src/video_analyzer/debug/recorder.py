"""Per-job writer of replayable Pass 1, verifier and stage-flow debug artifacts.

The recorder only reads pipeline state: it never mutates candidates, anchors or the draft, and
every write failure is logged and swallowed, so the draft is identical with and without a debug
directory. Without a debug directory every method returns immediately.
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Concatenate
from uuid import UUID

from pydantic import BaseModel

from video_analyzer.debug.models import (
    CHUNK_RAW_GLOB,
    PASS1_DIRNAME,
    AnchorDecisionRecord,
    AnchorInputRecord,
    AnchorOutputRecord,
    AnchorReconciliationArtifact,
    DiscardedAnchorRecord,
    GoalCauseArtifactRecord,
    GoalCausesArtifact,
    GoalLinkRecord,
    GoalLinksArtifact,
    MergedCandidateRecord,
    MergedCandidatesArtifact,
    MergeMemberRecord,
    Pass1ChunkRawArtifact,
    PeriodAssignmentRecord,
    PeriodSegmentationArtifact,
    SegmentedPeriodRecord,
    StageRecord,
    StagesArtifact,
    VerdictArtifactRecord,
    VerdictsArtifact,
    anchor_reconciliation_path,
    chunk_raw_path,
    goal_causes_path,
    goal_links_path,
    merged_candidates_path,
    period_segmentation_path,
    stages_path,
    verdicts_path,
)
from video_analyzer.debug.redaction import ArtifactRedactor
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_decisions import AnchorInput, AnchorReconciliationResult
from video_analyzer.pass1.deduplicator import DeduplicationResult, MergeProvenance, RawEventKey
from video_analyzer.pass1.gemini_client import Pass1RequestInfo
from video_analyzer.pass1.goal_linker import GoalLinkDecision, GoalLinkResult
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import (
    PeriodChange,
    PeriodSegmentationResult,
    SegmentedPeriod,
)
from video_analyzer.schemas.draft import DraftEvent
from video_analyzer.verifier.goal_stoppage import PostRefinementGoalCheck
from video_analyzer.verifier.models import GoalCauseOutcome, VerdictRecord, VerificationResult

logger = logging.getLogger(__name__)

STAGE_DEDUP = "pass1_dedup"
STAGE_RECONCILE = "anchor_reconcile"
STAGE_VERIFIER_EVENTS = "verifier_events"
STAGE_VERIFIER_ANCHORS = "verifier_anchors"
STAGE_PERIOD_SEGMENTATION = "period_segmentation"
STAGE_ANCHOR_REFINEMENT = "anchor_refinement"
STAGE_GOAL_STOPPAGE_EVENTS = "goal_stoppage_events"
STAGE_GOAL_STOPPAGE_ANCHORS = "goal_stoppage_anchors"
STAGE_DEAD_TIME = "dead_time_filter"
STAGE_PASS2 = "pass2"
UNTRACKED_ID = "untracked"

ChunkResults = Sequence[tuple[VideoChunk, Pass1ChunkResult]]


def _guarded[**P](
    method: Callable[Concatenate[ReplayRecorder, P], None],
) -> Callable[Concatenate[ReplayRecorder, P], None]:
    """Skip ``method`` without a debug dir and log (never raise) any recording failure."""

    @functools.wraps(method)
    def wrapper(self: ReplayRecorder, *args: P.args, **kwargs: P.kwargs) -> None:
        if not self.enabled:
            return
        try:
            method(self, *args, **kwargs)
        except Exception as exc:  # Debug output must never fail the job.
            logger.warning("Debug artifact recording failed in %s: %s", method.__name__, exc)

    return wrapper


def raw_event_id(key: RawEventKey) -> str:
    """Stable id of one raw Pass 1 event, e.g. ``chunk003/event012``."""
    return f"chunk{key.chunk_index:03d}/event{key.event_index:03d}"


def raw_anchor_id(chunk_index: int, anchor_index: int) -> str:
    """Stable id of one raw Pass 1 anchor, e.g. ``chunk003/anchor002``."""
    return f"chunk{chunk_index:03d}/anchor{anchor_index:03d}"


def candidate_id(index: int) -> str:
    """Stable id of the ``index``-th (1-based) merged candidate, e.g. ``cand007``."""
    return f"cand{index:03d}"


def anchor_id(index: int) -> str:
    """Stable id of the ``index``-th (1-based) reconciled anchor, e.g. ``anchor004``."""
    return f"anchor{index:03d}"


def goal_cause_id(index: int) -> str:
    """Stable id of the ``index``-th (1-based) candidate created by goal back-tracking."""
    return f"goal_cause{index:03d}"


def inferred_anchor_id(index: int) -> str:
    """Stable id of the ``index``-th (1-based) anchor inferred by a stage (not by Pass 1)."""
    return f"inferred{index:03d}"


class ReplayRecorder:
    """Writes the replay artifacts of one job under ``debug_dir``."""

    def __init__(
        self,
        debug_dir: Path | None,
        job_id: UUID,
        redactor: ArtifactRedactor | None = None,
    ) -> None:
        self._debug_dir = debug_dir
        self._job_id = job_id
        self._redactor = redactor or ArtifactRedactor()
        self._ids: dict[int, str] = {}
        self._stages: list[StageRecord] = []
        self._draft_event_ids: dict[str, UUID] = {}
        self._inferred_count = 0

    @property
    def enabled(self) -> bool:
        """True when artifacts are written."""
        return self._debug_dir is not None

    @property
    def _root(self) -> Path:
        assert self._debug_dir is not None, "recording methods run only when enabled"
        return self._debug_dir

    # ------------------------------------------------------------------ Pass 1

    @_guarded
    def record_pass1_chunks(
        self,
        chunk_results: ChunkResults,
        describe: Callable[[VideoChunk], Pass1RequestInfo],
    ) -> None:
        """Write ``pass1/chunk_NNN_raw.json`` for every chunk (pre-normalization payloads).

        Replay artifacts left by an earlier job in a reused debug directory are removed first,
        so the directory never mixes chunks of two runs. Pass 2 dumps are left untouched.

        Args:
            chunk_results: Chunks with the parsed Gemini response, as returned by the analyzer.
            describe: Returns the model name and prompt digest of a chunk's request.
        """
        self._remove_stale_artifacts()
        for chunk, result in chunk_results:
            info = describe(chunk)
            artifact = Pass1ChunkRawArtifact(
                job_id=self._job_id,
                chunk_index=chunk.index,
                start_sec=chunk.start_sec,
                end_sec=chunk.end_sec,
                model_name=info.model_name,
                prompt_sha256=info.prompt_sha256,
                response=result,
                token_usage=result.token_usage,
            )
            self._write(chunk_raw_path(self._root, chunk.index), artifact)

    @_guarded
    def record_deduplication(self, chunk_results: ChunkResults, dedup: DeduplicationResult) -> None:
        """Write ``pass1/merged_candidates.json`` and the dedup stage."""
        for index, candidate in enumerate(dedup.candidates, start=1):
            self._ids[id(candidate)] = candidate_id(index)
        provenance = dedup.provenance or [MergeProvenance((), ())] * len(dedup.candidates)
        artifact = MergedCandidatesArtifact(
            job_id=self._job_id,
            raw_event_count=dedup.raw_count,
            candidates=[
                self._candidate_record(candidate, origin)
                for candidate, origin in zip(dedup.candidates, provenance, strict=True)
            ],
            conflict_groups=[
                [self._id_of(member) for member in group.candidates]
                for group in dedup.conflict_groups
            ],
        )
        self._write(merged_candidates_path(self._root), artifact)
        raw_ids = [
            raw_event_id(RawEventKey(chunk.index, event_index))
            for chunk, result in chunk_results
            for event_index in range(len(result.period_events))
        ]
        self._add_stage(STAGE_DEDUP, raw_ids, self._ids_of(dedup.candidates))

    @_guarded
    def record_anchor_reconciliation(self, reconciliation: AnchorReconciliationResult) -> None:
        """Write ``pass1/anchor_reconciliation.json`` and the reconcile stage."""
        for index, anchor in enumerate(reconciliation.anchors, start=1):
            self._ids[id(anchor)] = anchor_id(index)
        by_input = {item.input_id: item for item in reconciliation.inputs}
        sources: dict[int, list[int]] = {}
        decisions: list[AnchorDecisionRecord] = []
        for decision in reconciliation.decisions:
            item = by_input[decision.input_id]
            if decision.output_index is not None:
                sources.setdefault(decision.output_index, []).append(decision.input_id)
            decisions.append(
                AnchorDecisionRecord(
                    input_id=decision.input_id,
                    decision=decision.kind,
                    reason=decision.reason,
                    period_number=item.period_number,
                    type=item.type,
                    video_time_sec=item.video_time_sec,
                    anchor_id=(
                        anchor_id(decision.output_index + 1)
                        if decision.output_index is not None
                        else None
                    ),
                )
            )
        artifact = AnchorReconciliationArtifact(
            job_id=self._job_id,
            inputs=[_anchor_input_record(item) for item in reconciliation.inputs],
            outputs=[
                _anchor_output_record(index, anchor, sources.get(index, []))
                for index, anchor in enumerate(reconciliation.anchors)
            ],
            decisions=decisions,
        )
        self._write(anchor_reconciliation_path(self._root), artifact)
        raw_ids = [_raw_anchor_id_of(item) for item in reconciliation.inputs]
        self._add_stage(STAGE_RECONCILE, raw_ids, self._ids_of(reconciliation.anchors))

    # ------------------------------------------------------------------ verifier

    @_guarded
    def record_verification(
        self,
        events_in: Sequence[Pass1EventCandidate],
        anchors_in: Sequence[Pass1AnchorCandidate],
        verification: VerificationResult,
        verifier_enabled: bool,
        model_name: str | None,
    ) -> None:
        """Write ``verifier/verdicts.json`` and the verifier stages."""
        artifact = VerdictsArtifact(
            job_id=self._job_id,
            verifier_enabled=verifier_enabled,
            model_name=model_name if verifier_enabled else None,
            verdicts=[self._verdict_record(record) for record in verification.verdicts],
        )
        self._write(verdicts_path(self._root), artifact)
        # Stoppage ends inferred for starts whose end was dropped are new anchors.
        self._register_inferred(verification.anchors)
        # Causes created by goal back-tracking are new events (#182).
        for index, candidate in enumerate(verification.goal_cause_candidates, start=1):
            self._ids[id(candidate)] = goal_cause_id(index)
        self._write(
            goal_causes_path(self._root),
            GoalCausesArtifact(
                job_id=self._job_id,
                goal_causes=[self._goal_cause_record(item) for item in verification.goal_causes],
            ),
        )
        self._add_stage(
            STAGE_VERIFIER_EVENTS, self._ids_of(events_in), self._ids_of(verification.events)
        )
        self._add_stage(
            STAGE_VERIFIER_ANCHORS, self._ids_of(anchors_in), self._ids_of(verification.anchors)
        )

    # ------------------------------------------------------------------ periods

    @_guarded
    def record_period_segmentation(
        self,
        anchors_in: Sequence[Pass1AnchorCandidate],
        segmentation: PeriodSegmentationResult,
    ) -> None:
        """Write ``pipeline/period_segmentation.json`` and the segmentation stage."""
        boundaries = [a for period in segmentation.periods for a in (period.start, period.end)]
        self._register_inferred([*segmentation.anchors, *boundaries])
        artifact = PeriodSegmentationArtifact(
            job_id=self._job_id,
            observed_boundaries=segmentation.observed_boundary_count,
            inferred_boundaries=segmentation.inferred_boundary_count,
            periods=[self._period_record(period) for period in segmentation.periods],
            assignments=[self._assignment_record(change) for change in segmentation.changes],
            discarded=[
                DiscardedAnchorRecord(
                    anchor_id=self._id_of(item.anchor),
                    type=item.anchor.type,
                    video_time_sec=item.anchor.video_time_sec,
                    period_number=item.anchor.period_number,
                    reason=item.reason,
                )
                for item in segmentation.discarded
            ],
            warnings=list(segmentation.warnings),
        )
        self._write(period_segmentation_path(self._root), artifact)
        self._add_stage(
            STAGE_PERIOD_SEGMENTATION, self._ids_of(anchors_in), self._ids_of(segmentation.anchors)
        )

    def _period_record(self, period: SegmentedPeriod) -> SegmentedPeriodRecord:
        return SegmentedPeriodRecord(
            period_number=period.period_number,
            start_anchor_id=self._id_of(period.start),
            start_sec=period.start.video_time_sec,
            start_inferred=period.start_inferred,
            end_anchor_id=self._id_of(period.end),
            end_sec=period.end.video_time_sec,
            end_inferred=period.end_inferred,
            active_sec=round(period.active_sec, 3),
            anchored=period.anchored,
        )

    def _assignment_record(self, change: PeriodChange) -> PeriodAssignmentRecord:
        subject = change.subject
        is_event = isinstance(subject, Pass1EventCandidate)
        return PeriodAssignmentRecord(
            subject_id=self._id_of(subject),
            subject_kind="event" if is_event else "anchor",
            video_time_sec=subject.video_time_sec,
            previous_period_number=change.previous_period,
            period_number=change.period_number,
            needs_review=subject.needs_review,
            review_reasons=list(subject.review_reasons) if is_event else [],
        )

    def _register_inferred(self, anchors: Sequence[Pass1AnchorCandidate]) -> None:
        """Give anchors created by a stage (not by Pass 1) a stable inferred id."""
        for anchor in anchors:
            if id(anchor) not in self._ids:
                self._inferred_count += 1
                self._ids[id(anchor)] = inferred_anchor_id(self._inferred_count)

    # ------------------------------------------------------------------ later stages

    @_guarded
    def record_anchor_refinement(
        self,
        anchors_in: Sequence[Pass1AnchorCandidate],
        anchors_out: Sequence[Pass1AnchorCandidate],
    ) -> None:
        """Record the stoppage-plausibility and first-touch refinement stage."""
        self._add_stage(
            STAGE_ANCHOR_REFINEMENT, self._ids_of(anchors_in), self._ids_of(anchors_out)
        )

    @_guarded
    def record_goal_stoppages(
        self,
        events_in: Sequence[Pass1EventCandidate],
        anchors_in: Sequence[Pass1AnchorCandidate],
        check: PostRefinementGoalCheck,
    ) -> None:
        """Record the post-refinement goal-stoppage check (#233, #236)."""
        self._add_stage(
            STAGE_GOAL_STOPPAGE_EVENTS, self._ids_of(events_in), self._ids_of(check.events)
        )
        self._add_stage(
            STAGE_GOAL_STOPPAGE_ANCHORS, self._ids_of(anchors_in), self._ids_of(check.anchors)
        )

    @_guarded
    def record_dead_time(
        self,
        events_in: Sequence[Pass1EventCandidate],
        events_out: Sequence[Pass1EventCandidate],
    ) -> None:
        """Record the dead-time filter stage."""
        self._add_stage(STAGE_DEAD_TIME, self._ids_of(events_in), self._ids_of(events_out))

    @_guarded
    def record_goal_links(
        self, events: Sequence[Pass1EventCandidate], result: GoalLinkResult
    ) -> None:
        """Write ``pipeline/goal_links.json`` (one record per goal)."""
        artifact = GoalLinksArtifact(
            job_id=self._job_id,
            links=[self._goal_link_record(events, decision) for decision in result.decisions],
        )
        self._write(goal_links_path(self._root), artifact)

    @_guarded
    def record_pass2(
        self,
        candidates: Sequence[Pass1EventCandidate],
        draft_events: Sequence[DraftEvent],
    ) -> None:
        """Record the Pass 2 stage and link candidate ids to draft event ids."""
        ids = self._ids_of(candidates)
        self._draft_event_ids = {
            key: event.id for key, event in zip(ids, draft_events, strict=False)
        }
        self._add_stage(STAGE_PASS2, ids, ids[: len(draft_events)])

    # ------------------------------------------------------------------ helpers

    def _candidate_record(
        self, candidate: Pass1EventCandidate, origin: MergeProvenance
    ) -> MergedCandidateRecord:
        return MergedCandidateRecord(
            candidate_id=self._id_of(candidate),
            video_time_sec=candidate.video_time_sec,
            period_number=candidate.period_number,
            event_definition_id=candidate.definition.event_definition_id,
            prompt_code=candidate.definition.prompt_code,
            acting_team=candidate.acting_team,
            tracked_attack_direction=candidate.tracked_attack_direction,
            actor_bbox_normalized=(
                list(candidate.actor_bbox_normalized)
                if candidate.actor_bbox_normalized is not None
                else None
            ),
            pool_zone_hint=candidate.pool_zone_hint,
            goal_side=candidate.goal_side,
            cap_color_hint=candidate.cap_color_hint,
            confidence=candidate.confidence,
            needs_review=candidate.needs_review,
            review_reasons=list(candidate.review_reasons),
            evidence=candidate.evidence,
            source_chunks=list(origin.source_chunks),
            merged_from=[
                MergeMemberRecord(
                    raw_event_id=raw_event_id(member.key),
                    chunk_index=member.key.chunk_index,
                    event_index=member.key.event_index,
                    video_time_sec=member.video_time_sec,
                    confidence=member.confidence,
                )
                for member in origin.members
            ],
        )

    def _goal_link_record(
        self, events: Sequence[Pass1EventCandidate], decision: GoalLinkDecision
    ) -> GoalLinkRecord:
        goal = events[decision.goal_index]
        cause = events[decision.cause_index] if decision.cause_index is not None else None
        return GoalLinkRecord(
            goal_id=self._id_of(goal),
            goal_video_time_sec=goal.video_time_sec,
            goal_event_definition_id=goal.definition.event_definition_id,
            period_number=goal.period_number,
            outcome=decision.outcome,
            cause_id=self._id_of(cause) if cause is not None else None,
            cause_video_time_sec=cause.video_time_sec if cause is not None else None,
            cause_event_definition_id=(
                cause.definition.event_definition_id if cause is not None else None
            ),
            cause_class=decision.cause_class,
            active_sec=decision.active_sec,
        )

    def _verdict_record(self, record: VerdictRecord) -> VerdictArtifactRecord:
        return VerdictArtifactRecord(
            item_id=record.item_id,
            item_kind="anchor" if record.is_anchor else "event",
            subject_id=self._ids.get(record.subject_object_id),
            video_time_sec=record.video_time_sec,
            period_number=record.period_number,
            label=record.label,
            event_definition_id=record.event_definition_id,
            clip_start_sec=record.clip_start_sec,
            clip_end_sec=record.clip_end_sec,
            fps=record.fps,
            status=record.status,
            verdict=record.verdict,
            relabel_prompt_code=record.relabel_prompt_code,
            relabel_event_definition_id=record.relabel_event_definition_id,
            retime_offset_sec=record.retime_offset_sec,
            acting_team=record.acting_team,
            is_live_play=record.is_live_play,
            actor_cap_color=record.actor_cap_color,
            confidence=record.confidence,
            rationale=record.rationale,
            stoppage_reason=record.stoppage_reason,
            goal_cues=None if record.goal_cues is None else list(record.goal_cues),
            actor_bbox_normalized=_list_or_none(record.actor_bbox_normalized),
            actor_time_sec=record.actor_time_sec,
            final_label=record.final_label,
            final_event_definition_id=record.final_event_definition_id,
            final_video_time_sec=record.final_video_time_sec,
            model_name=record.model_name,
            survived=record.survived,
        )

    def _goal_cause_record(self, outcome: GoalCauseOutcome) -> GoalCauseArtifactRecord:
        return GoalCauseArtifactRecord(
            item_id=outcome.item_id,
            goal_id=self._ids.get(outcome.goal_object_id, UNTRACKED_ID),
            goal_video_time_sec=outcome.goal_video_time_sec,
            goal_event_definition_id=outcome.goal_event_definition_id,
            clip_start_sec=outcome.clip_start_sec,
            clip_end_sec=outcome.clip_end_sec,
            status=outcome.status,
            cause_id=self._ids.get(outcome.cause_object_id) if outcome.cause_object_id else None,
            cause_prompt_code=outcome.cause_prompt_code,
            cause_event_definition_id=outcome.cause_event_definition_id,
            cause_video_time_sec=outcome.cause_video_time_sec,
            confidence=outcome.confidence,
            rationale=outcome.detail,
            actor_bbox_normalized=_list_or_none(outcome.actor_bbox_normalized),
            actor_time_sec=outcome.actor_time_sec,
        )

    def _remove_stale_artifacts(self) -> None:
        """Delete replay artifacts of a previous run; an empty directory is left unchanged."""
        root = self._root
        stale = [
            *(root / PASS1_DIRNAME).glob(CHUNK_RAW_GLOB),
            merged_candidates_path(root),
            anchor_reconciliation_path(root),
            verdicts_path(root),
            goal_causes_path(root),
            period_segmentation_path(root),
            goal_links_path(root),
            stages_path(root),
        ]
        for path in stale:
            path.unlink(missing_ok=True)

    def _id_of(self, item: object) -> str:
        return self._ids.get(id(item), UNTRACKED_ID)

    def _ids_of(self, items: Sequence[object]) -> list[str]:
        return [self._id_of(item) for item in items]

    def _add_stage(self, name: str, input_ids: list[str], output_ids: list[str]) -> None:
        """Append one stage and rewrite ``pipeline/stages.json`` (partial runs stay readable)."""
        self._stages.append(
            StageRecord(
                name=name,
                input_count=len(input_ids),
                output_count=len(output_ids),
                input_ids=input_ids,
                output_ids=output_ids,
            )
        )
        artifact = StagesArtifact(
            job_id=self._job_id,
            stages=list(self._stages),
            draft_event_ids=dict(self._draft_event_ids),
        )
        self._write(stages_path(self._root), artifact)

    def _write(self, path: Path, artifact: BaseModel) -> None:
        """Serialize, redact and write one artifact; failures never reach the pipeline."""
        try:
            payload = self._redactor.redact(artifact.model_dump(mode="json", by_alias=True))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Could not write debug artifact %s: %s", path, exc)


def _list_or_none(values: Sequence[float] | None) -> list[float] | None:
    """A copy of ``values`` for an artifact, or ``None``."""
    return None if values is None else list(values)


def _raw_anchor_id_of(item: AnchorInput) -> str:
    return raw_anchor_id(item.chunk_index, item.anchor_index)


def _anchor_input_record(item: AnchorInput) -> AnchorInputRecord:
    return AnchorInputRecord(
        input_id=item.input_id,
        raw_anchor_id=_raw_anchor_id_of(item),
        chunk_index=item.chunk_index,
        anchor_index=item.anchor_index,
        offset_sec=item.offset_sec,
        video_time_sec=item.video_time_sec,
        period_number=item.period_number,
        type=item.type,
        confidence=item.confidence,
        evidence=item.evidence,
        stoppage_reason=item.stoppage_reason,
    )


def _anchor_output_record(
    index: int, anchor: Pass1AnchorCandidate, source_input_ids: list[int]
) -> AnchorOutputRecord:
    return AnchorOutputRecord(
        anchor_id=anchor_id(index + 1),
        video_time_sec=anchor.video_time_sec,
        period_number=anchor.period_number,
        type=anchor.type,
        confidence=anchor.confidence,
        needs_review=anchor.needs_review,
        evidence=anchor.evidence,
        source_input_ids=source_input_ids,
        stoppage_reason=anchor.stoppage_reason,
    )
