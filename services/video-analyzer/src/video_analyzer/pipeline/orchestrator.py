"""End-to-end video analysis orchestrator (Pass 1, verification, Pass 2)."""

from __future__ import annotations

import logging
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from video_analyzer.config import Settings
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.debug.redaction import ArtifactRedactor
from video_analyzer.detectors.base import BaseObjectDetector
from video_analyzer.detectors.concurrency import ConcurrencyLimitedDetector, TimedDetector
from video_analyzer.gemini.resilience import (
    BreakerReason,
    GeminiCallBlockedError,
    GeminiJobScope,
    current_job_scope,
    job_scope,
)
from video_analyzer.media.ffmpeg_client import (
    ExtractedFrame,
    FFmpegCancelledError,
    FFmpegClient,
    VideoChunk,
    VideoProbeResult,
)
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler
from video_analyzer.pass1.chunk_context import ChunkPeriodEstimator, Pass1ChunkContext
from video_analyzer.pass1.chunk_time import normalize_chunk_result
from video_analyzer.pass1.dead_time_filter import build_stoppage_intervals, filter_dead_time_events
from video_analyzer.pass1.deduplicator import EventDeduplicator
from video_analyzer.pass1.gemini_client import BasePass1Analyzer
from video_analyzer.pass1.goal_linker import GoalLinkRules, Interval, link_goals
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
)
from video_analyzer.pass1.period_segmenter import PeriodRules, PeriodSegmenter
from video_analyzer.pass2.actor_matcher import (
    MIN_BALL_DETECTIONS,
    ActorMatcher,
    ActorMatchResult,
    BallEvidence,
    MatchedTracklet,
)
from video_analyzer.pass2.assist_scorer_guard import (
    ActorIdentity,
    AssistScorerDecision,
    RankedActor,
    confident_cap,
    decide_assist,
    live_identity,
    ranked_actors,
    scorer_distinct_pairs,
    scorer_identity,
    tracklet_boxes,
)
from video_analyzer.pass2.auto_confirm_gates import verified_conflict_indices
from video_analyzer.pass2.cap_color_retry import (
    CapColorRetry,
    CapColorRetryStatus,
    runner_up_actor,
)
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapResolutionResult
from video_analyzer.pass2.crop_filters import CropSelectionContext
from video_analyzer.pass2.crop_selector import CropSelector, SelectedCrops
from video_analyzer.pass2.debug_artifacts import (
    Pass2Counters,
    Pass2DebugRecord,
    build_event_payload,
    chosen_bbox_on_frame,
    nearest_frame,
    write_detection_overlay,
    write_event_json,
    write_summary_json,
)
from video_analyzer.pass2.event_attribution import (
    AttributionInputs,
    Pass2EventRecord,
    cap_question,
    expected_cap_color,
    read_cap,
    reading_rejected,
    resolve_attribution,
)
from video_analyzer.pass2.failure_reasons import (
    REVIEW_ASSIST_SAME_AS_SCORER,
    REVIEW_OCR_CAP_COLOR_MISMATCH,
    REVIEW_SHOT_DIRECTION_INCONSISTENT,
    Pass2FailureReason,
    failure_reason_for_breaker,
)
from video_analyzer.pass2.goalkeeper_attribution import (
    GoalkeeperAttribution,
    GoalkeeperContext,
    GoalkeeperRules,
    attribute_goalkeeper,
    collect_attributed_exclusions,
    event_review_reasons,
    exclusion_actor_id,
)
from video_analyzer.pass2.known_readings import (
    CapSheet,
    CapSheetReader,
    KnownReadings,
    with_pictures,
    without_pictures,
)
from video_analyzer.pass2.lineup_matcher import (
    ActorEvidence,
    LineupMatcher,
    LineupMatchOutcome,
    flag_for_review,
)
from video_analyzer.pass2.refined_matching import TimeRefinement, kept_ball_samples, scene_evidence
from video_analyzer.pass2.roster_filter import role_allowed_caps
from video_analyzer.pass2.scene_filter import SceneFilter
from video_analyzer.pass2.shot_direction import ShotDirectionCheck, candidate_shot_direction
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.time_anchoring import anchor_event_time, event_hint
from video_analyzer.pass2.tracker import BoTSortTracker, TrackingResult, Tracklet
from video_analyzer.pipeline.anchor_refinement import refine_segmented_anchors
from video_analyzer.pipeline.budget_scaling import ScaledJobLimits, scale_job_limits
from video_analyzer.pipeline.model_metadata import build_model_metadata
from video_analyzer.pipeline.orientation_stage import OrientationResolution, OrientationStage
from video_analyzer.pipeline.parallel import ordered_lagged_map, ordered_parallel_map
from video_analyzer.pipeline.progress import ProgressTracker
from video_analyzer.pipeline.timestamp_aligner import (
    resolve_video_start_utc,
    synthesize_closed_presences,
    to_utc_timestamp,
)
from video_analyzer.pipeline.verification_stage import VerificationJob, VerificationStage
from video_analyzer.schemas.draft import (
    DraftEvent,
    DraftTimeAnchor,
    GeminiTokenUsage,
    GeminiUsageDiagnostics,
    ModelMetadata,
    PipelineDiagnostics,
    VideoAnalysisDraft,
    VideoMetadata,
)
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport.context import AnalysisContext, build_analysis_context
from video_analyzer.sport.profile import Pass2Window, resolve_exclusion_duration_sec
from video_analyzer.usage import build_gemini_usage_diagnostics
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.goal_stoppage import (
    check_final_score,
    reconcile_post_refinement_goals,
)
from video_analyzer.verifier.models import VerificationResult

logger = logging.getLogger(__name__)

_PASS1_PROGRESS_BASE = 15
_PASS1_PROGRESS_SPAN = 35
_VERIFICATION_PROGRESS = 52
_PASS1_CHUNKS_DIRNAME = "pass1_chunks"
# Pass 2 shares one progress range: Phase A (3 units per event) and Phase B (1 unit per event)
# interleave batch by batch, so a single monotonic counter covers both.
PASS2_PROGRESS_BASE = 55
PASS2_PROGRESS_SPAN = 40
_PHASE_A_PROGRESS_UNITS = 3
_PHASE_B_PROGRESS_UNITS = 1

Pass2EventSink = Callable[[Pass2EventRecord], None]
"""Called from the worker threads of Pass 2, so it must be thread-safe."""


class JobCancelledError(RuntimeError):
    """Raised when an in-flight video analysis job is cancelled cooperatively."""


@dataclass(slots=True)
class _PhaseATimings:
    """Cumulative seconds spent in each Phase A sub-stage for one event."""

    extraction_sec: float = 0.0
    detection_sec: float = 0.0
    tracking_sec: float = 0.0
    crop_selection_sec: float = 0.0

    @property
    def total_sec(self) -> float:
        return (
            self.extraction_sec + self.detection_sec + self.tracking_sec + self.crop_selection_sec
        )


@dataclass(slots=True)
class _PreparedEvent:
    """Phase A output for one event: selected cap crops (or why there are none)."""

    event_index: int
    candidate: Pass1EventCandidate
    has_spatial_hint: bool
    selected_crops: SelectedCrops | None = None
    failure_reason: Pass2FailureReason | None = None
    actor_match_tied: bool = False
    cap_ambiguous: bool = False
    timings: _PhaseATimings = field(default_factory=_PhaseATimings)
    warnings: list[str] = field(default_factory=list)
    # Per-frame ball/goal detections feed the soft ball-proximity bonus and debug counters.
    tracking: TrackingResult | None = None
    actor_match_score: float | None = None
    actor_team_class: TeamClass | None = None
    actor_runner_up_margin: float | None = None
    match_result: ActorMatchResult | None = None
    matched_summary: dict[str, object] | None = None
    crop_report: list[dict[str, object]] = field(default_factory=list)
    # Role window the frames were extracted for and the anchored event time (#205).
    pass2_window: Pass2Window | None = None
    time_anchor: TimeRefinement | None = None
    # Guardrail evidence (#207): ball evidence of the pick and the shot-direction check.
    actor_ball_evidence: BallEvidence | None = None
    shot_direction: ShotDirectionCheck | None = None
    # Runner-up crops for the single cap color retry (#208); released after Phase B.
    retry_actor: RankedActor | None = None
    retry_crops: SelectedCrops | None = None

    @property
    def matching_time_sec(self) -> float:
        """Time matching, crops and the overlay centre on: the anchored, else the Pass 1 time."""
        if self.time_anchor is not None:
            return self.time_anchor.refined_time_sec
        return self.candidate.video_time_sec


@dataclass(slots=True)
class _CapOutcome:
    """Phase B output for one event."""

    cap_result: CapResolutionResult | None = None
    token_usage: GeminiTokenUsage | None = None
    failure_reason: Pass2FailureReason | None = None
    elapsed_sec: float = 0.0
    used_fallback: bool = False
    blocked_by_breaker: bool = False
    warnings: list[str] = field(default_factory=list)
    retry: CapColorRetry | None = None
    """The single cap OCR retry after a cap color mismatch (#208); ``None`` when none ran."""


@dataclass(frozen=True, slots=True)
class _Pass2Context:
    """Read-only job inputs shared by every Pass 2 task."""

    video_path: Path
    probe: VideoProbeResult
    request: AnalyzeJobRequest
    analysis: AnalysisContext
    cancel_event: threading.Event | None
    debug_dir: Path | None
    # 1-based Pass 2 event indices of the candidates that lead to a goal.
    lead_to_goal_indices: frozenset[int] = frozenset()
    # 1-based indices of verified Pass 2 events with another verified event within 1.0 s.
    conflict_indices: frozenset[int] = frozenset()
    # 0-based (cause, goal) positions of the linked assists the scorer guard checks (#207).
    scorer_pairs: tuple[tuple[int, int], ...] = ()
    # Verified stoppage intervals per period: goalkeeper exclusions are timed in active play.
    stoppage_intervals: Mapping[int, Sequence[Interval]] = field(default_factory=dict)
    # Replay only (#206): never call a cap resolver; actors and frame evidence are still produced.
    skip_ocr: bool = False
    # Receives the crops and the evidence of every event as soon as its cap was read.
    on_event: Pass2EventSink | None = None
    # Replaces the cap resolver when all caps were read in advance (#291).
    known_readings: KnownReadings | None = None

    def needs_scorer_evidence(self, event_index: int) -> bool:
        """The event is a goal linked to an assist: keep its per-frame evidence (#207)."""
        return any(goal + 1 == event_index for _, goal in self.scorer_pairs)

    def allowed_caps_for(self, candidate: Pass1EventCandidate) -> list[int]:
        """Cap numbers a reading for ``candidate`` may resolve to: the role-valid roster (#210)."""
        return role_allowed_caps(
            self.analysis.lineup, candidate.definition.event_definition_id, self.analysis.profile
        )

    def is_goalkeeper_role(self, candidate: Pass1EventCandidate) -> bool:
        """True for strict goalkeeper events, attributed from the lineup role (#180)."""
        return self.analysis.profile.is_strict_goalkeeper_event(
            candidate.definition.event_definition_id
        )


@dataclass(slots=True)
class _Pass2Result:
    """Everything Pass 2 contributes to the final draft."""

    events: list[DraftEvent] = field(default_factory=list)
    windows_processed: int = 0
    timings: dict[str, float] = field(default_factory=dict)
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)

    @property
    def resolved_count(self) -> int:
        return sum(1 for event in self.events if event.match_lineup_id is not None)

    @property
    def unresolved_count(self) -> int:
        return len(self.events) - self.resolved_count


class _CapBreakerState:
    """Phase B state shared across tasks: remembers that the Gemini breaker has opened."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reason: BreakerReason | None = None
        self._detail = ""
        self.fallback_lock = threading.Lock()

    @property
    def reason(self) -> BreakerReason | None:
        return self._reason

    @property
    def detail(self) -> str:
        return self._detail

    def block(self, reason: BreakerReason, detail: str = "") -> None:
        with self._lock:
            if self._reason is None:
                self._reason = reason
                self._detail = detail


@dataclass(frozen=True, slots=True)
class Pass2ReplayJob:
    """Inputs of :meth:`VideoAnalysisOrchestrator.replay_pass2` rebuilt from saved artifacts."""

    video_path: Path
    request: AnalyzeJobRequest
    candidates: Sequence[Pass1EventCandidate]
    video_start_utc: datetime
    debug_dir: Path | None
    lead_to_goal_causes: frozenset[int] = frozenset()
    stoppage_intervals: Mapping[int, Sequence[Interval]] = field(default_factory=dict)
    skip_ocr: bool = False
    progress_callback: Callable[[str, int], None] | None = None
    cancel_event: threading.Event | None = None
    on_event: Pass2EventSink | None = None


@dataclass(frozen=True, slots=True)
class _TrackedReplay:
    """A replay whose players were tracked, but whose caps were not read yet."""

    replay: Pass2ReplayJob
    ctx: _Pass2Context
    prepared: list[_PreparedEvent]


@dataclass(slots=True)
class Pass2ReplayOutcome:
    """What a Pass 2 replay contributes: events plus usage diagnostics."""

    events: list[DraftEvent]
    windows_processed: int
    warnings: list[str]
    timings: dict[str, float]
    gemini_usage: GeminiUsageDiagnostics
    # Token usage of every cap resolver call, for callers that add up several stages.
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)


class VideoAnalysisOrchestrator:
    """Coordinates Pass 1 (VLM), clip verification and Pass 2 (4K tracking + cap resolution)."""

    def __init__(
        self,
        settings: Settings,
        ffmpeg_client: FFmpegClient,
        pass1_analyzer: BasePass1Analyzer,
        detector: BaseObjectDetector,
        cap_resolver: BaseCapResolver,
        deduplicator: EventDeduplicator | None = None,
        anchor_reconciler: AnchorReconciler | None = None,
        tracker: BoTSortTracker | None = None,
        actor_matcher: ActorMatcher | None = None,
        crop_selector: CropSelector | None = None,
        lineup_matcher: LineupMatcher | None = None,
        fallback_cap_resolver: BaseCapResolver | None = None,
        verifier: BaseEventVerifier | None = None,
    ) -> None:
        self._settings = settings
        self._ffmpeg = ffmpeg_client
        self._pass1 = pass1_analyzer
        self._detector = self._limit_detector_concurrency(detector, settings)
        self._cap_resolver = cap_resolver
        self._fallback_cap_resolver = fallback_cap_resolver
        self._verifier = verifier
        self._deduplicator = deduplicator or EventDeduplicator()
        self._anchor_reconciler = anchor_reconciler or AnchorReconciler()
        self._tracker = tracker or BoTSortTracker()
        self._actor_matcher = actor_matcher or ActorMatcher(
            refinement_enabled=settings.pass2_refined_actor_matching
        )
        self._crop_selector = crop_selector or CropSelector()
        self._lineup_matcher = lineup_matcher or LineupMatcher(settings.pass2_min_actor_margin)
        self._orientation = OrientationStage(ffmpeg_client)
        # One semaphore for ALL Phase A tasks: bounds simultaneous 4K ffmpeg decoders (RAM/CPU).
        self._extraction_slots = threading.BoundedSemaphore(
            settings.ffmpeg_extraction_max_concurrency
        )

    def share_extraction_slots(self, slots: threading.BoundedSemaphore) -> None:
        """Count other video decoders towards the limit of simultaneous frame extractions.

        Args:
            slots: Replace the own slots; the other decoders hold one of them while they run.
        """
        self._extraction_slots = slots

    @contextmanager
    def _extraction_slot(self, cancel_event: threading.Event | None) -> Iterator[None]:
        """Hold one 4K extraction slot, staying responsive to cancellation while waiting."""
        while not self._extraction_slots.acquire(timeout=0.1):
            self._check_cancelled(cancel_event)
        try:
            yield
        finally:
            self._extraction_slots.release()

    @staticmethod
    def _limit_detector_concurrency(
        detector: BaseObjectDetector,
        settings: Settings,
    ) -> BaseObjectDetector:
        """Wrap the detector in ONE global limiter shared by all Phase A tasks.

        Remote providers may overlap up to ``DETECTOR_MAX_CONCURRENCY`` calls; local providers
        (ONNX/YOLO) are serialized.
        """
        if isinstance(detector, ConcurrencyLimitedDetector):
            return detector
        limit = settings.detector_max_concurrency if detector.supports_concurrent_inference else 1
        return ConcurrencyLimitedDetector(detector, limit)

    def run(
        self,
        request: AnalyzeJobRequest,
        cancel_event: threading.Event | None = None,
        progress_callback: Callable[[str, int], None] | None = None,
        debug_dir: Path | None = None,
    ) -> VideoAnalysisDraft:
        """Execute the full two-pass analysis and return a TTA-compatible draft."""
        scope = GeminiJobScope(
            max_calls=self._settings.gemini_max_calls_per_job,
            max_cost_usd=self._settings.gemini_max_estimated_cost_usd,
        )
        with job_scope(scope):
            try:
                return self._run_job(request, cancel_event, progress_callback, debug_dir, scope)
            except FFmpegCancelledError as exc:
                raise JobCancelledError(str(exc)) from exc

    def _run_job(
        self,
        request: AnalyzeJobRequest,
        cancel_event: threading.Event | None,
        progress_callback: Callable[[str, int], None] | None,
        debug_dir: Path | None,
        scope: GeminiJobScope,
    ) -> VideoAnalysisDraft:
        t_start = time.monotonic()
        timings: dict[str, float] = {}
        warnings: list[str] = []

        with tempfile.TemporaryDirectory(
            prefix=f"tta_va_{request.job_id}_",
            dir=self._settings.work_dir,
            ignore_cleanup_errors=True,
        ) as tmp_root:
            work_dir = Path(tmp_root)
            self._report(progress_callback, "probing_video", 5)
            self._check_cancelled(cancel_event)

            t_probe = time.monotonic()
            video_path = self._ffmpeg.resolve_source_path(
                request.video_source,
                work_dir,
                cancel_event=cancel_event,
            )
            probe = self._ffmpeg.probe(video_path, cancel_event=cancel_event)
            timings["probe"] = round(time.monotonic() - t_probe, 3)
            limits = self._apply_duration_scaled_limits(scope, probe)

            video_start_utc, start_source, start_warnings = resolve_video_start_utc(
                requested_start_utc=request.video_start_utc,
                duration_sec=probe.duration_sec,
            )
            warnings.extend(start_warnings)

            analysis = build_analysis_context(request.match_snapshot, request.runtime_hints)
            recorder = self._replay_recorder(request, analysis, debug_dir)
            period_rules = PeriodRules.for_match(
                analysis.snapshot.sport_configuration, analysis.profile
            )
            chunk_results, pass1_timings, normalize_warnings = self._run_pass1(
                video_path=video_path,
                probe=probe,
                request=request,
                analysis=analysis,
                work_dir=work_dir,
                cancel_event=cancel_event,
                progress_callback=progress_callback,
                recorder=recorder,
                period_rules=period_rules,
            )
            timings.update(pass1_timings)
            warnings.extend(normalize_warnings)

            dedup = self._deduplicator.process_detailed(
                chunk_results=chunk_results,
                event_definitions=analysis.detectable_events,
                total_duration_sec=probe.duration_sec,
                min_confidence=request.analysis_options.min_event_confidence,
                profile=analysis.profile,
            )
            warnings.extend(dedup.warnings)
            recorder.record_deduplication(chunk_results, dedup)

            reconciliation = self._anchor_reconciler.reconcile_detailed(
                chunk_results=chunk_results,
                total_duration_sec=probe.duration_sec,
                period_rules=period_rules,
                stoppage_clock_rule=analysis.profile.stoppage_clock_rule,
            )
            anchor_cands = reconciliation.anchors
            warnings.extend(reconciliation.warnings)
            recorder.record_anchor_reconciliation(reconciliation)

            mezzanine_path = FFmpegClient.mezzanine_path(work_dir / _PASS1_CHUNKS_DIRNAME)
            t_orientation = time.monotonic()
            resolution = self._orientation.resolve(
                analysis, chunk_results, anchor_cands, mezzanine_path, period_rules, cancel_event
            )
            timings["orientation"] = round(time.monotonic() - t_orientation, 3)
            warnings.extend(resolution.warnings)

            # Anchors are verified first, then events with the side of their verified period.
            verification, verifier_sec = self._run_verification(
                VerificationJob(
                    analysis=analysis,
                    dedup=dedup,
                    anchors=anchor_cands,
                    mezzanine_path=mezzanine_path,
                    work_dir=work_dir,
                    period_rules=period_rules,
                    duration_sec=probe.duration_sec,
                    max_candidates=limits.verifier_max_candidates,
                    cancel_event=cancel_event,
                ),
                resolution,
                progress_callback,
            )
            timings["pass1Verification"] = verifier_sec
            warnings.extend(verification.warnings)
            recorder.record_verification(
                dedup.candidates,
                anchor_cands,
                verification,
                verifier_enabled=self._verifier is not None,
                model_name=self._settings.gemini_verifier_model,
            )

            # Periods are numbered by time only after verification, so dropped or re-timed
            # anchors can never leave stale period labels behind.
            segmentation = PeriodSegmenter(period_rules).segment(
                verification.anchors, verification.events, probe.duration_sec
            )
            warnings.extend(segmentation.warnings)
            recorder.record_period_segmentation(verification.anchors, segmentation)

            # Final periods are known: drop implausible stoppages, then move every PeriodStart
            # from the sprint whistle to the first ball touch.
            refinement = refine_segmented_anchors(
                segmentation.anchors, segmentation.events, analysis.profile
            )
            warnings.extend(refinement.warnings)
            recorder.record_anchor_refinement(segmentation.anchors, refinement.anchors)

            # The refinement may have dropped the stoppage behind a goal, and only now are the
            # stoppage durations final: check the goals once more before anything uses them.
            goal_check = reconcile_post_refinement_goals(
                segmentation.events,
                refinement.anchors,
                refinement.plausibility.dropped,
                analysis.profile,
            )
            warnings.extend(goal_check.warnings)
            recorder.record_goal_stoppages(segmentation.events, refinement.anchors, goal_check)

            live_events, dead_time_warnings = filter_dead_time_events(
                goal_check.events, goal_check.anchors
            )
            warnings.extend(dead_time_warnings)
            recorder.record_dead_time(goal_check.events, live_events)

            # Dead time is judged on the verified labels first: its grace depends on the event
            # type, so a polarity relabel must never be what pushes a live goal into dead time.
            oriented = self._orientation.finalize(analysis, live_events, resolution.orientation)
            warnings.extend(oriented.warnings)
            if request.runtime_hints.final_score is not None:
                warnings.extend(
                    check_final_score(
                        oriented.events, request.runtime_hints.final_score, analysis.profile
                    )
                )
            # The goal linker, the Pass 2 debug indices and the draft all follow this order.
            events_cand = sorted(
                oriented.events, key=lambda event: (event.video_time_sec, event.period_number)
            )
            draft_anchors = self._to_draft_anchors(goal_check.anchors, video_start_utc)

            # Goal labels and polarities are final: link each goal to the action behind it.
            goal_links = link_goals(
                events_cand, goal_check.anchors, GoalLinkRules.for_profile(analysis.profile)
            )
            recorder.record_goal_links(events_cand, goal_links)

            pass2 = self._run_pass2(
                video_path=video_path,
                probe=probe,
                request=request,
                analysis=analysis,
                candidates=events_cand,
                video_start_utc=video_start_utc,
                cancel_event=cancel_event,
                progress_callback=progress_callback,
                debug_dir=debug_dir,
                warnings=warnings,
                lead_to_goal_causes=goal_links.cause_indices(),
                stoppage_intervals=build_stoppage_intervals(
                    goal_check.anchors, include_unverified_trailing=False
                ),
            )
            timings.update(pass2.timings)
            recorder.record_pass2(events_cand, pass2.events)
            warnings.extend(self._breaker_warnings(scope))

            gemini_usage = build_gemini_usage_diagnostics(
                pass1_model=self._settings.gemini_pass1_model,
                pass1_usages=[res.token_usage for _, res in chunk_results],
                pass2_model=self._settings.gemini_pass2_model,
                pass2_usages=pass2.usages,
                pricing_table=self._settings.resolved_gemini_model_pricing,
                verifier_model=self._settings.gemini_verifier_model,
                verifier_usages=verification.usages,
            )
            presences = synthesize_closed_presences(
                events=pass2.events,
                anchors=draft_anchors,
                video_start_utc=video_start_utc,
                enabled=request.analysis_options.generate_player_presences,
            )

            timings["total"] = round(time.monotonic() - t_start, 3)
            detector_info = self._detector.provider_info()

            self._check_cancelled(cancel_event)
            self._report(progress_callback, "completed", 100)
            return VideoAnalysisDraft(
                schema_version="1.0",
                job_id=request.job_id,
                match_id=request.match_id,
                tracked_team_id=request.tracked_team_id,
                status="completed",
                video_metadata=VideoMetadata(
                    duration_sec=round(probe.duration_sec, 3),
                    width=probe.width,
                    height=probe.height,
                    fps=probe.fps,
                    has_audio=probe.has_audio,
                    video_start_utc=video_start_utc,
                    video_start_utc_source=start_source,
                ),
                model_metadata=self._build_model_metadata(request, detector_info),
                time_anchors=draft_anchors,
                events=pass2.events,
                player_presences=presences,
                diagnostics=PipelineDiagnostics(
                    pass1_chunks_processed=len(chunk_results),
                    pass1_raw_candidate_count=dedup.raw_count,
                    deduplicated_event_count=len(dedup.candidates),
                    pass2_windows_processed=pass2.windows_processed,
                    resolved_actor_count=pass2.resolved_count,
                    unresolved_actor_count=pass2.unresolved_count,
                    warnings=warnings,
                    timings_sec=timings,
                    gemini_usage=gemini_usage,
                    orientation=oriented.diagnostics,
                ),
            )

    def replay_pass2(self, replay: Pass2ReplayJob) -> Pass2ReplayOutcome:
        """Run only the Pass 2 stage on rebuilt candidates (no Pass 1, verifier or video upload).

        Used by ``replay-pass2`` (#206): the candidates, goal causes and stoppages come from the
        saved artifacts of an earlier run. Gemini cap OCR is skipped when ``replay.skip_ocr``.
        A caller that already runs in a Gemini job scope, like Match Studio, keeps its budget.

        Raises:
            FFmpegCancelledError: When ffmpeg is cancelled.
            JobCancelledError: When ``replay.cancel_event`` is set between two events.
        """
        scope = self._replay_scope()
        warnings: list[str] = []
        with job_scope(scope):
            probe = self._ffmpeg.probe(replay.video_path, replay.cancel_event)
            self._apply_duration_scaled_limits(scope, probe)
            result = self._run_pass2(
                video_path=replay.video_path,
                probe=probe,
                request=replay.request,
                analysis=build_analysis_context(
                    replay.request.match_snapshot, replay.request.runtime_hints
                ),
                candidates=list(replay.candidates),
                video_start_utc=replay.video_start_utc,
                cancel_event=replay.cancel_event,
                progress_callback=replay.progress_callback,
                debug_dir=replay.debug_dir,
                warnings=warnings,
                lead_to_goal_causes=replay.lead_to_goal_causes,
                stoppage_intervals=replay.stoppage_intervals,
                replay=replay,
            )
            warnings.extend(self._breaker_warnings(scope))
        return self._replay_outcome(result, warnings)

    def replay_pass2_together(
        self,
        replays: Sequence[Pass2ReplayJob],
        read_sheets: CapSheetReader,
        progress_callback: Callable[[str, int], None] | None = None,
    ) -> list[Pass2ReplayOutcome]:
        """Like :meth:`replay_pass2` for several teams, but all their caps are read at once.

        The players of all teams are tracked first. Then ``read_sheets`` gets the crops of all
        events, and after that the crops of all runners-up that the cap colors of the first
        readings ask for. No other request is made.

        Args:
            replays: One replay per team; their progress callbacks are ignored.
            read_sheets: Reads all crops of a round.
            progress_callback: Receives the progress of all replays.

        Raises:
            FFmpegCancelledError: When ffmpeg is cancelled.
            JobCancelledError: When the cancel event of a replay is set between two events.
        """
        units = _PHASE_A_PROGRESS_UNITS + _PHASE_B_PROGRESS_UNITS
        progress = ProgressTracker(
            progress_callback,
            "pass2_tracking",
            sum(len(replay.candidates) for replay in replays) * units,
            PASS2_PROGRESS_BASE,
            PASS2_PROGRESS_SPAN,
        )
        scope, readings = self._replay_scope(), KnownReadings()
        with job_scope(scope):
            tracked = [self._track_replay(replay, scope, readings, progress) for replay in replays]
            for is_retry in (False, True):
                sheets = [
                    sheet
                    for item in tracked
                    for sheet in self._unread_sheets(item, readings, is_retry=is_retry)
                ]
                if sheets:
                    readings.learn(sheets, read_sheets(sheets, is_retry))
            return [self._finish_replay(item, scope, progress) for item in tracked]

    def _track_replay(
        self,
        replay: Pass2ReplayJob,
        scope: GeminiJobScope,
        readings: KnownReadings,
        progress: ProgressTracker,
    ) -> _TrackedReplay:
        """Run Phase A for all events, keeping only the contact sheets of their crops."""
        probe = self._ffmpeg.probe(replay.video_path, replay.cancel_event)
        self._apply_duration_scaled_limits(scope, probe)
        candidates, batch_size = list(replay.candidates), self._settings.pass2_batch_size
        ctx = self._pass2_context(
            video_path=replay.video_path,
            probe=probe,
            request=replay.request,
            analysis=build_analysis_context(
                replay.request.match_snapshot, replay.request.runtime_hints
            ),
            candidates=candidates,
            cancel_event=replay.cancel_event,
            debug_dir=replay.debug_dir,
            lead_to_goal_causes=replay.lead_to_goal_causes,
            stoppage_intervals=replay.stoppage_intervals,
            replay=replay,
            known_readings=readings,
        )
        prepared: list[_PreparedEvent] = []
        for offset in range(0, len(candidates), batch_size):
            batch = self._run_phase_a(
                candidates[offset : offset + batch_size], ctx, progress, first_index=offset + 1
            )
            for item in batch:
                item.selected_crops = without_pictures(item.selected_crops)
                item.retry_crops = without_pictures(item.retry_crops)
            prepared.extend(batch)
        return _TrackedReplay(replay, ctx, prepared)

    def _unread_sheets(
        self, tracked: _TrackedReplay, readings: KnownReadings, *, is_retry: bool
    ) -> Iterator[CapSheet]:
        """Yield the sheets of one round, see :meth:`replay_pass2_together`."""
        ctx = tracked.ctx
        for item in tracked.prepared:
            crops = item.selected_crops
            if is_retry:
                first = readings.result_of(crops)
                crops = item.retry_crops if self._wants_color_retry(item, first, ctx) else None
            if crops is None or ctx.skip_ocr:
                continue
            allowed_caps = ctx.allowed_caps_for(item.candidate)
            question = cap_question(item.candidate, ctx.analysis, allowed_caps)
            yield CapSheet(crops, question, item.candidate)

    def _finish_replay(
        self, tracked: _TrackedReplay, scope: GeminiJobScope, progress: ProgressTracker
    ) -> Pass2ReplayOutcome:
        """Run Phase B with the known readings and build the events."""
        ctx, warnings = tracked.ctx, list[str]()
        outcomes = self._run_phase_b(tracked.prepared, ctx, _CapBreakerState(), progress)
        result = self._pass2_result(
            tracked.prepared, outcomes, ctx, tracked.replay.video_start_utc, warnings
        )
        warnings.extend(self._breaker_warnings(scope))
        return self._replay_outcome(result, warnings)

    def _replay_scope(self) -> GeminiJobScope:
        """Return the Gemini budget of the caller, or a new one."""
        return current_job_scope() or GeminiJobScope(
            max_calls=self._settings.gemini_max_calls_per_job,
            max_cost_usd=self._settings.gemini_max_estimated_cost_usd,
        )

    def _replay_outcome(self, result: _Pass2Result, warnings: list[str]) -> Pass2ReplayOutcome:
        usage = build_gemini_usage_diagnostics(
            pass1_model=self._settings.gemini_pass1_model,
            pass1_usages=[],
            pass2_model=self._settings.gemini_pass2_model,
            pass2_usages=result.usages,
            pricing_table=self._settings.resolved_gemini_model_pricing,
            verifier_model=self._settings.gemini_verifier_model,
            verifier_usages=[],
        )
        return Pass2ReplayOutcome(
            events=result.events,
            windows_processed=result.windows_processed,
            warnings=warnings,
            timings=result.timings,
            gemini_usage=usage,
            usages=result.usages,
        )

    def _replay_recorder(
        self,
        request: AnalyzeJobRequest,
        analysis: AnalysisContext,
        debug_dir: Path | None,
    ) -> ReplayRecorder:
        """Build the job's replay recorder (a no-op without a debug directory)."""
        if debug_dir is None:
            return ReplayRecorder(None, request.job_id)
        redactor = ArtifactRedactor.for_job(analysis.lineup, self._settings)
        return ReplayRecorder(debug_dir, request.job_id, redactor)

    def _build_model_metadata(
        self,
        request: AnalyzeJobRequest,
        detector_info: dict[str, str],
    ) -> ModelMetadata:
        settings = self._settings
        metadata = build_model_metadata(
            settings, detector_info, skip_pass2=request.analysis_options.skip_pass2
        )
        metadata.verifier_model = settings.gemini_verifier_model
        if self._verifier is not None:
            metadata.verifier_fast_model = settings.resolved_verifier_fast_model
        return metadata

    @staticmethod
    def _to_draft_anchors(
        anchor_cands: list[Pass1AnchorCandidate],
        video_start_utc: datetime,
    ) -> list[DraftTimeAnchor]:
        return [
            DraftTimeAnchor(
                id=uuid4(),
                period_number=a.period_number,
                type=a.type,
                video_time_sec=a.video_time_sec,
                timestamp=to_utc_timestamp(video_start_utc, a.video_time_sec),
                confidence=round(a.confidence, 4),
                needs_review=a.needs_review,
                evidence=a.evidence,
            )
            for a in anchor_cands
        ]

    def _run_verification(
        self,
        job: VerificationJob,
        resolution: OrientationResolution,
        progress_callback: Callable[[str, int], None] | None,
    ) -> tuple[VerificationResult, float]:
        """Run the two-phase clip verifier; each phase fails open on its own."""
        stage = VerificationStage(self._verifier, self._settings)
        if not stage.enabled or not (job.dedup.candidates or job.anchors):
            return stage.run(job, resolution), 0.0
        self._report(progress_callback, "pass1_verification", _VERIFICATION_PROGRESS)
        self._check_cancelled(job.cancel_event)
        started = time.monotonic()
        result = stage.run(job, resolution)
        return result, round(time.monotonic() - started, 3)

    def _apply_duration_scaled_limits(
        self, scope: GeminiJobScope, probe: VideoProbeResult
    ) -> ScaledJobLimits:
        """Raise the job's Gemini budget for long videos and return the scaled limits."""
        limits = scale_job_limits(self._settings, probe.duration_sec)
        scope.budget.raise_limits(max_calls=limits.max_calls, max_cost_usd=limits.max_cost_usd)
        logger.info(
            "Gemini job limits for a %.1f-minute video: max calls %s, max estimated cost %s USD, "
            "verifier candidates %d.",
            limits.duration_minutes,
            scope.budget.max_calls,
            scope.budget.max_cost_usd,
            limits.verifier_max_candidates,
        )
        return limits

    @staticmethod
    def _breaker_warnings(scope: GeminiJobScope) -> list[str]:
        return [
            f"Gemini {breaker.name} circuit breaker opened ({breaker.reason}): {breaker.detail}"
            for breaker in scope.open_breakers()
        ]

    # ------------------------------------------------------------------ Pass 1

    def _run_pass1(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        request: AnalyzeJobRequest,
        analysis: AnalysisContext,
        work_dir: Path,
        cancel_event: threading.Event | None,
        progress_callback: Callable[[str, int], None] | None,
        recorder: ReplayRecorder | None = None,
        period_rules: PeriodRules | None = None,
    ) -> tuple[list[tuple[VideoChunk, Pass1ChunkResult]], dict[str, float], list[str]]:
        opts = request.analysis_options
        self._report(progress_callback, "pass1_chunking", 10)
        chunk_timings: dict[str, float] = {}
        t_chunk = time.monotonic()
        chunks = self._ffmpeg.create_pass1_chunks(
            video_path=video_path,
            probe=probe,
            output_dir=work_dir / _PASS1_CHUNKS_DIRNAME,
            chunk_duration_sec=opts.pass1_chunk_duration_sec,
            overlap_sec=opts.pass1_overlap_sec,
            target_height=opts.pass1_target_height,
            mezzanine_fps=opts.mezzanine_fps,
            cancel_event=cancel_event,
            timings=chunk_timings,
        )
        chunk_sec = round(time.monotonic() - t_chunk, 3)

        t_vlm = time.monotonic()
        progress = ProgressTracker(
            progress_callback,
            "pass1_vlm",
            len(chunks),
            _PASS1_PROGRESS_BASE,
            _PASS1_PROGRESS_SPAN,
        )

        estimator = ChunkPeriodEstimator(
            period_rules or PeriodRules(), probe.duration_sec, self._anchor_reconciler
        )
        contexts: dict[int, Pass1ChunkContext] = {}

        def analyze(
            chunk: VideoChunk, earlier: list[tuple[VideoChunk, Pass1ChunkResult]]
        ) -> tuple[VideoChunk, Pass1ChunkResult]:
            chunk_context = estimator.context_for(chunk, earlier)
            contexts[chunk.index] = chunk_context
            result = self._pass1.analyze_chunk_in_context(analysis, chunk, chunk_context)
            progress.advance()
            return chunk, result

        # Results are merged by chunk index (input order). Chunk i is told the period that
        # chunks 0..i-lag place it in (#182); the lag equals the concurrency, so the prompts
        # depend only on PASS1_MAX_CONCURRENCY, and 1 sees every earlier chunk.
        concurrency = self._settings.pass1_max_concurrency
        chunk_results = ordered_lagged_map(
            analyze,
            chunks,
            concurrency,
            lag=concurrency,
            before_task=lambda: self._check_cancelled(cancel_event),
        )
        vlm_sec = round(time.monotonic() - t_vlm, 3)
        if recorder is not None:
            recorder.record_pass1_chunks(
                chunk_results,
                lambda chunk: self._pass1.describe_request(
                    analysis, chunk, contexts.get(chunk.index)
                ),
            )
        chunk_results, normalize_warnings = self._normalize_chunk_results(chunk_results)
        return (
            chunk_results,
            {
                "pass1TranscodeAndChunk": chunk_sec,
                "pass1Mezzanine": chunk_timings.get("pass1Mezzanine", 0.0),
                "pass1ChunkSlicing": chunk_timings.get("pass1ChunkSlicing", 0.0),
                "pass1Vlm": vlm_sec,
            },
            normalize_warnings,
        )

    @staticmethod
    def _normalize_chunk_results(
        chunk_results: list[tuple[VideoChunk, Pass1ChunkResult]],
    ) -> tuple[list[tuple[VideoChunk, Pass1ChunkResult]], list[str]]:
        """Convert global-timeline offsets to chunk-relative ones before dedup and anchors."""
        normalized: list[tuple[VideoChunk, Pass1ChunkResult]] = []
        warnings: list[str] = []
        for chunk, result in chunk_results:
            fixed, chunk_warnings = normalize_chunk_result(chunk, result)
            normalized.append((chunk, fixed))
            warnings.extend(chunk_warnings)
        return normalized, warnings

    # ------------------------------------------------------------------ Pass 2

    def _run_pass2(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        request: AnalyzeJobRequest,
        analysis: AnalysisContext,
        candidates: list[Pass1EventCandidate],
        video_start_utc: datetime,
        cancel_event: threading.Event | None,
        progress_callback: Callable[[str, int], None] | None,
        debug_dir: Path | None,
        warnings: list[str],
        lead_to_goal_causes: frozenset[int] = frozenset(),
        stoppage_intervals: Mapping[int, Sequence[Interval]] | None = None,
        replay: Pass2ReplayJob | None = None,
    ) -> _Pass2Result:
        """Resolve actors and build draft events; ``lead_to_goal_causes`` are 0-based indices.

        A ``replay`` with ``skip_ocr`` skips every cap resolver call (tracking, time anchoring and
        crop selection still run), so caps stay unresolved.

        ``stoppage_intervals`` are the verified stoppages per period, as the goal linker uses
        them; the goalkeeper attribution measures exclusions in active play time with them.
        """
        ctx = self._pass2_context(
            video_path=video_path,
            probe=probe,
            request=request,
            analysis=analysis,
            candidates=candidates,
            cancel_event=cancel_event,
            debug_dir=debug_dir,
            lead_to_goal_causes=lead_to_goal_causes,
            stoppage_intervals=stoppage_intervals,
            replay=replay,
        )
        if request.analysis_options.skip_pass2:
            prepared = [self._skipped_event(i, cand) for i, cand in enumerate(candidates, 1)]
            outcomes = [_CapOutcome() for _ in prepared]
        else:
            prepared, outcomes = self._run_pass2_batches(candidates, ctx, progress_callback)
        return self._pass2_result(prepared, outcomes, ctx, video_start_utc, warnings)

    @staticmethod
    def _pass2_context(
        video_path: Path,
        probe: VideoProbeResult,
        request: AnalyzeJobRequest,
        analysis: AnalysisContext,
        candidates: list[Pass1EventCandidate],
        cancel_event: threading.Event | None,
        debug_dir: Path | None,
        lead_to_goal_causes: frozenset[int],
        stoppage_intervals: Mapping[int, Sequence[Interval]] | None,
        replay: Pass2ReplayJob | None,
        known_readings: KnownReadings | None = None,
    ) -> _Pass2Context:
        """Collect what all Pass 2 tasks of one team need; see :meth:`_run_pass2`."""
        return _Pass2Context(
            video_path=video_path,
            probe=probe,
            request=request,
            analysis=analysis,
            cancel_event=cancel_event,
            debug_dir=debug_dir,
            lead_to_goal_indices=frozenset(index + 1 for index in lead_to_goal_causes),
            conflict_indices=frozenset(
                index + 1 for index in verified_conflict_indices(candidates)
            ),
            stoppage_intervals=dict(stoppage_intervals or {}),
            skip_ocr=replay is not None and replay.skip_ocr,
            on_event=replay.on_event if replay is not None else None,
            scorer_pairs=tuple(
                scorer_distinct_pairs(candidates, lead_to_goal_causes, analysis.profile)
            ),
            known_readings=known_readings,
        )

    def _pass2_result(
        self,
        prepared: list[_PreparedEvent],
        outcomes: list[_CapOutcome],
        ctx: _Pass2Context,
        video_start_utc: datetime,
        warnings: list[str],
    ) -> _Pass2Result:
        """Build the draft events of one team and add up what they have cost."""
        result = _Pass2Result()
        if not ctx.request.analysis_options.skip_pass2:
            result.windows_processed = sum(
                1 for item in prepared if not ctx.is_goalkeeper_role(item.candidate)
            )
        counters = Pass2Counters()
        for item, outcome in zip(prepared, outcomes, strict=True):
            warnings.extend(item.warnings)
            warnings.extend(outcome.warnings)
            if outcome.token_usage is not None:
                result.usages.append(outcome.token_usage)
            if outcome.retry is not None and outcome.retry.token_usage is not None:
                result.usages.append(outcome.retry.token_usage)
        result.events = self._finish_events(prepared, outcomes, ctx, video_start_utc, counters)
        warnings.extend(self._attribution_summary(counters, ctx.debug_dir))
        warnings.extend(self._fallback_summary(outcomes, result.events))
        result.timings = self._pass2_timings(prepared, outcomes)
        return result

    def _finish_events(
        self,
        prepared: list[_PreparedEvent],
        outcomes: list[_CapOutcome],
        ctx: _Pass2Context,
        video_start_utc: datetime,
        counters: Pass2Counters,
    ) -> list[DraftEvent]:
        """Build every draft event, in input order.

        Strict goalkeeper events are attributed last: an exclusion of the goalkeeper must be
        resolved to its lineup entry before the goalkeeper's later events are decided.
        """
        finished: dict[int, DraftEvent] = {}
        goalkeeper_positions: list[int] = []
        assist_decisions = self._assist_scorer_decisions(prepared, outcomes, ctx)
        for position, (item, outcome) in enumerate(zip(prepared, outcomes, strict=True)):
            if ctx.is_goalkeeper_role(item.candidate):
                goalkeeper_positions.append(position)
                continue
            finished[position] = self._finish_event(
                item, outcome, ctx, video_start_utc, counters, assist_decisions.get(position)
            )
        if goalkeeper_positions:
            goalkeeper_ctx = self._goalkeeper_context(prepared, finished, ctx)
            for position in goalkeeper_positions:
                finished[position] = self._finish_goalkeeper_event(
                    prepared[position], goalkeeper_ctx, ctx, video_start_utc, counters
                )
        return [finished[position] for position in range(len(prepared))]

    @classmethod
    def _assist_scorer_decisions(
        cls,
        prepared: list[_PreparedEvent],
        outcomes: list[_CapOutcome],
        ctx: _Pass2Context,
    ) -> dict[int, AssistScorerDecision]:
        """``ASSIST_SAME_AS_SCORER`` verdict of every linked assist, keyed by 0-based position.

        Runs once every event has its pick and cap reading, because an assist and its goal may
        be resolved in different Pass 2 batches. An event with an accepted cap color retry
        (#208) is identified by the runner-up it was resolved to, not by its rejected pick.
        """
        profile = ctx.analysis.profile
        min_confidence = ctx.request.analysis_options.min_cap_confidence
        decisions: dict[int, AssistScorerDecision] = {}
        for cause, goal in ctx.scorer_pairs:
            assist = prepared[cause]
            tracklets = assist.tracking.tracklets if assist.tracking is not None else []
            assist_identity = _retry_identity(assist, outcomes[cause], min_confidence)
            if assist_identity is None:
                assist_cap = cls._color_checked_cap(assist.candidate, outcomes[cause], ctx)
                assist_identity = live_identity(assist.match_result, assist_cap, min_confidence)
            goal_identity = _retry_identity(prepared[goal], outcomes[goal], min_confidence)
            if goal_identity is None:
                goal_cap = cls._color_checked_cap(prepared[goal].candidate, outcomes[goal], ctx)
                goal_identity = scorer_identity(
                    prepared[goal].match_result, goal_cap, min_confidence
                )
            decisions[cause] = decide_assist(
                assist_identity,
                goal_identity,
                ranked_actors(assist.match_result),
                {tracklet.track_id: tracklet_boxes(tracklet) for tracklet in tracklets},
                prepared[goal].event_index,
                profile.pass2_guardrails,
            )
        return decisions

    @staticmethod
    def _exclusion_actor(candidate: Pass1EventCandidate, event: DraftEvent) -> UUID | None:
        """Lineup entry a finished event counts against if it is an exclusion (#235)."""
        return exclusion_actor_id(
            event.match_lineup_id,
            [item.match_lineup_id for item in event.candidate_lineup_ids],
            set(event.review_reasons) - set(event_review_reasons(candidate)),
        )

    @classmethod
    def _goalkeeper_context(
        cls,
        prepared: list[_PreparedEvent],
        finished: Mapping[int, DraftEvent],
        ctx: _Pass2Context,
    ) -> GoalkeeperContext:
        """Lineup, hint, attributed exclusions and stoppages shared by the goalkeeper events."""
        analysis = ctx.analysis
        resolved = [
            (
                prepared[position].candidate,
                cls._exclusion_actor(prepared[position].candidate, event),
            )
            for position, event in finished.items()
        ]
        return GoalkeeperContext(
            lineup=analysis.lineup,
            profile=analysis.profile,
            starting_goalkeeper_cap=analysis.hints.starting_goalkeeper_cap_number,
            exclusions=collect_attributed_exclusions(
                resolved, GoalkeeperRules.for_profile(analysis.profile)
            ),
            stoppage_intervals=ctx.stoppage_intervals,
            exclusion_lookback_sec=resolve_exclusion_duration_sec(
                analysis.profile, analysis.event_catalog
            ),
        )

    def _finish_goalkeeper_event(
        self,
        item: _PreparedEvent,
        goalkeeper_ctx: GoalkeeperContext,
        ctx: _Pass2Context,
        video_start_utc: datetime,
        counters: Pass2Counters,
    ) -> DraftEvent:
        """Attribute a strict goalkeeper event from the lineup role (no tracking, crops or OCR)."""
        attribution = attribute_goalkeeper(item.candidate, goalkeeper_ctx)
        lineup = self._goalkeeper_lineup_outcome(attribution)
        if ctx.skip_ocr:
            lineup = replace(lineup, match_lineup_id=None, resolved_cap_number=None)
        counters.record_event(None, False, MIN_BALL_DETECTIONS)
        if ctx.debug_dir is not None:
            self._write_event_json(
                item, _CapOutcome(), lineup, None, ctx, attribution.to_debug_dict()
            )
        is_lead_to_goal = item.event_index in ctx.lead_to_goal_indices
        return self._build_draft_event(item.candidate, lineup, video_start_utc, is_lead_to_goal)

    @staticmethod
    def _goalkeeper_lineup_outcome(attribution: GoalkeeperAttribution) -> LineupMatchOutcome:
        return LineupMatchOutcome(
            match_lineup_id=attribution.match_lineup_id,
            resolved_cap_number=attribution.resolved_cap_number,
            cap_confidence=None,
            candidate_lineup_ids=attribution.candidate_lineup_ids,
            needs_review=attribution.needs_review,
            review_reasons=attribution.review_reasons,
        )

    @staticmethod
    def _skipped_event(event_index: int, candidate: Pass1EventCandidate) -> _PreparedEvent:
        return _PreparedEvent(
            event_index=event_index,
            candidate=candidate,
            has_spatial_hint=candidate.actor_bbox_normalized is not None,
        )

    @staticmethod
    def _pass2_timings(
        prepared: list[_PreparedEvent],
        outcomes: list[_CapOutcome],
    ) -> dict[str, float]:
        """Cumulative per-stage seconds across events (can exceed wall-clock when parallel)."""
        cap_sec = sum(outcome.elapsed_sec for outcome in outcomes)
        return {
            "pass2ExtractAndTrack": round(sum(p.timings.total_sec for p in prepared), 3),
            "pass2CapResolution": round(cap_sec, 3),
            "pass2FrameExtraction": round(sum(p.timings.extraction_sec for p in prepared), 3),
            "pass2DetectorInference": round(sum(p.timings.detection_sec for p in prepared), 3),
            "pass2Tracking": round(sum(p.timings.tracking_sec for p in prepared), 3),
            "pass2CropSelection": round(sum(p.timings.crop_selection_sec for p in prepared), 3),
            "pass2CapOcr": round(cap_sec, 3),
        }

    def _run_pass2_batches(
        self,
        candidates: list[Pass1EventCandidate],
        ctx: _Pass2Context,
        progress_callback: Callable[[str, int], None] | None,
    ) -> tuple[list[_PreparedEvent], list[_CapOutcome]]:
        """Run Phase A then Phase B over bounded batches of events.

        Every event still goes through Phase A (tracking, crop selection) before Phase B (cap
        resolution), but only ``PASS2_BATCH_SIZE`` crop bundles are alive at once, so peak memory
        no longer grows with match length. The breaker state is shared by all batches, so a
        tripped Gemini breaker keeps affecting the remaining events.
        """
        batch_size = self._settings.pass2_batch_size
        progress = ProgressTracker(
            progress_callback,
            "pass2_tracking",
            len(candidates) * (_PHASE_A_PROGRESS_UNITS + _PHASE_B_PROGRESS_UNITS),
            PASS2_PROGRESS_BASE,
            PASS2_PROGRESS_SPAN,
        )
        state = _CapBreakerState()
        prepared: list[_PreparedEvent] = []
        outcomes: list[_CapOutcome] = []
        for offset in range(0, len(candidates), batch_size):
            batch = self._run_phase_a(
                candidates[offset : offset + batch_size], ctx, progress, first_index=offset + 1
            )
            outcomes.extend(self._run_phase_b(batch, ctx, state, progress))
            prepared.extend(batch)
        return prepared, outcomes

    # -------------------------------------------------------- Pass 2 / Phase A

    def _run_phase_a(
        self,
        candidates: list[Pass1EventCandidate],
        ctx: _Pass2Context,
        progress: ProgressTracker,
        first_index: int = 1,
    ) -> list[_PreparedEvent]:
        """Extract frames, detect, track and select crops for every event of one batch."""

        def prepare(indexed: tuple[int, Pass1EventCandidate]) -> _PreparedEvent:
            prepared = self._prepare_event(indexed[0], indexed[1], ctx)
            progress.advance("pass2_tracking", _PHASE_A_PROGRESS_UNITS)
            return prepared

        return ordered_parallel_map(
            prepare,
            list(enumerate(candidates, start=first_index)),
            self._settings.pass2_phase_a_max_concurrency,
            before_task=lambda: self._check_cancelled(ctx.cancel_event),
        )

    def _prepare_event(
        self,
        event_index: int,
        candidate: Pass1EventCandidate,
        ctx: _Pass2Context,
    ) -> _PreparedEvent:
        prepared = self._skipped_event(event_index, candidate)
        if ctx.is_goalkeeper_role(candidate):
            # Attributed from the goalkeeper role: no frames, tracking, crops or cap OCR.
            return prepared
        frames = self._extract_frames(prepared, ctx)
        if not frames:
            prepared.failure_reason = Pass2FailureReason.NO_FRAMES_EXTRACTED
            prepared.warnings.append(
                f"Event #{event_index} ({candidate.definition.short_name} at "
                f"{candidate.video_time_sec}s): no frames extracted in Pass 2 window."
            )
            return prepared

        matched = self._track_and_match(prepared, frames, ctx)
        if matched is None:
            match_result = prepared.match_result
            prepared.failure_reason = (
                match_result.failure_reason if match_result else None
            ) or Pass2FailureReason.NO_PLAYER_TRACKLET_MATCHED
        else:
            self._select_crops(prepared, matched, frames, ctx)
            self._select_retry_crops(prepared, frames, ctx)
        self._write_detection_overlay(prepared, frames, matched, ctx)
        return prepared

    @staticmethod
    def _write_detection_overlay(
        prepared: _PreparedEvent,
        frames: list[ExtractedFrame],
        matched: MatchedTracklet | None,
        ctx: _Pass2Context,
    ) -> None:
        """Write the all-detections overlay, also for unmatched and no-crop events."""
        frame = nearest_frame(frames, prepared.matching_time_sec)
        if ctx.debug_dir is None or frame is None or prepared.tracking is None:
            return
        write_detection_overlay(
            debug_dir=ctx.debug_dir,
            event_idx=prepared.event_index,
            frame=frame,
            tracking=prepared.tracking,
            target_bbox_normalized=prepared.candidate.actor_bbox_normalized,
            chosen_bbox=chosen_bbox_on_frame(matched.tracklet if matched else None, frame.index),
        )

    def _extract_frames(self, prepared: _PreparedEvent, ctx: _Pass2Context) -> list[ExtractedFrame]:
        opts = ctx.request.analysis_options
        default = Pass2Window.symmetric(opts.pass2_window_half_sec)
        window = ctx.analysis.profile.pass2_window(
            prepared.candidate.definition.event_definition_id, default
        )
        prepared.pass2_window = window
        with self._extraction_slot(ctx.cancel_event):
            # Timed inside the slot so queueing behind other windows is not counted as decoding.
            started = time.monotonic()
            frames = self._ffmpeg.extract_window_frames(
                video_path=ctx.video_path,
                # An asymmetric role window is the symmetric window around its own centre.
                center_sec=prepared.candidate.video_time_sec + window.center_offset_sec,
                half_window_sec=window.span_sec / 2.0,
                total_duration_sec=ctx.probe.duration_sec,
                sample_fps=opts.pass2_sample_fps,
                frame_width=ctx.probe.width,
                frame_height=ctx.probe.height,
                video_stream_index=ctx.probe.video_stream_index,
                detector_input_width=self._settings.detector_input_width,
                cancel_event=ctx.cancel_event,
            )
            prepared.timings.extraction_sec = time.monotonic() - started
        if window != default:
            _log_role_window(prepared, window, default, len(frames), opts.pass2_sample_fps)
        return frames

    def _track_and_match(
        self,
        prepared: _PreparedEvent,
        frames: list[ExtractedFrame],
        ctx: _Pass2Context,
    ) -> MatchedTracklet | None:
        timed_detector = TimedDetector(self._detector)
        started = time.monotonic()
        tracking = self._tracker.track_window_with_scene(
            frames,
            timed_detector,
            ctx.analysis.profile.cap_zone_geometry,
            ctx.analysis.profile.max_balls_per_frame,
            self._scene_filter(ctx),
        )
        elapsed = time.monotonic() - started
        prepared.tracking = tracking
        prepared.timings.detection_sec = timed_detector.elapsed_sec
        prepared.timings.tracking_sec = max(0.0, elapsed - timed_detector.elapsed_sec)
        prepared.time_anchor = self._anchor_time(prepared, tracking, frames[0], ctx)
        prepared.shot_direction = candidate_shot_direction(
            prepared.candidate,
            ctx.analysis.profile,
            kept_ball_samples(tracking.ball_detections),
            prepared.time_anchor,
            (frames[0].native_width, frames[0].native_height),
        )

        match_result = self._actor_matcher.match_detailed(
            candidate=prepared.candidate,
            tracklets=tracking.tracklets,
            context=ctx.analysis,
            frame_width=frames[0].native_width,
            frame_height=frames[0].native_height,
            frames=frames,
            ball_detections=tracking.ball_detections,
            collect_frame_evidence=(
                ctx.debug_dir is not None or ctx.needs_scorer_evidence(prepared.event_index)
            ),
            scene=scene_evidence(tracking),
            time_anchor=prepared.time_anchor,
        )
        prepared.match_result = match_result
        prepared.actor_ball_evidence = match_result.ball_evidence()
        matched = match_result.matched
        if matched is not None:
            prepared.has_spatial_hint = matched.has_spatial_hint
            prepared.actor_match_tied = matched.is_tied
            prepared.actor_match_score = matched.match_score
            prepared.actor_team_class = matched.team_class
            prepared.actor_runner_up_margin = matched.runner_up_margin
            prepared.matched_summary = {
                "trackId": matched.tracklet.track_id,
                "matchScore": matched.match_score,
                "teamClass": str(matched.team_class),
                "isTied": matched.is_tied,
                "runnerUpMargin": matched.runner_up_margin,
                "teamDiagnostics": list(
                    matched.team_evidence.diagnostics if matched.team_evidence else ()
                ),
                "ballEvidence": (
                    prepared.actor_ball_evidence.to_debug_dict()
                    if prepared.actor_ball_evidence is not None
                    else None
                ),
            }
        return matched

    def _anchor_time(
        self,
        prepared: _PreparedEvent,
        tracking: TrackingResult,
        frame: ExtractedFrame,
        ctx: _Pass2Context,
    ) -> TimeRefinement:
        """Time anchoring stage (#205): the ball release in the role window, before matching.

        Runs on the kept ball detections and the Pass 1 hint only, whatever
        ``PASS2_REFINED_ACTOR_MATCHING`` says. With ``PASS2_TIME_ANCHORING=false`` or without a
        detectable release, the Pass 1 time is kept.
        """
        hint = event_hint(prepared.candidate, ctx.analysis.profile, prepared.pass2_window)
        return anchor_event_time(
            hint,
            tracking.ball_detections,
            frame.native_width,
            frame.native_height,
            enabled=self._settings.pass2_time_anchoring,
        )

    def _scene_filter(self, ctx: _Pass2Context) -> SceneFilter | None:
        """#204 water and world-static suppression of this job, or ``None`` when disabled."""
        if not self._settings.pass2_scene_filter:
            return None
        profile = ctx.analysis.profile
        pool_roi = ctx.request.runtime_hints.pool_roi
        return SceneFilter(
            ball=profile.ball_filter_spec,
            water=profile.water_mask_spec,
            pool_roi=tuple(pool_roi) if pool_roi else None,
        )

    def _select_crops(
        self,
        prepared: _PreparedEvent,
        matched: MatchedTracklet,
        frames: list[ExtractedFrame],
        ctx: _Pass2Context,
    ) -> None:
        started = time.monotonic()
        selected = self._crop_selector.select_and_build_sheet(
            tracklet=matched.tracklet,
            frames=frames,
            max_crops=ctx.request.analysis_options.pass2_max_crops_per_track,
            selection_context=self._crop_selection_context(prepared, matched.tracklet, ctx),
            observation_report=prepared.crop_report,
        )
        prepared.timings.crop_selection_sec = time.monotonic() - started
        if selected is None:
            prepared.failure_reason = Pass2FailureReason.NO_USABLE_CAP_CROPS
            return
        prepared.selected_crops = selected
        prepared.cap_ambiguous = selected.has_ambiguous_cap
        if ctx.debug_dir is not None:
            self._crop_selector.save_debug_artifacts(
                debug_dir=ctx.debug_dir,
                event_idx=prepared.event_index,
                selected=selected,
                frames=frames,
                obs=matched.nearest_observation,
            )

    def _select_retry_crops(
        self,
        prepared: _PreparedEvent,
        frames: list[ExtractedFrame],
        ctx: _Pass2Context,
    ) -> None:
        """Select the runner-up's crops for the single cap color retry (#208).

        Runs while the window frames are still decoded, so Phase B can retry without decoding
        again. Skipped with ``--skip-ocr``, when the retry is disabled, without crops of the
        pick, and without an eligible runner-up.
        """
        if ctx.skip_ocr or not self._settings.pass2_cap_color_retry:
            return
        if prepared.selected_crops is None or prepared.tracking is None:
            return
        actor = runner_up_actor(prepared.match_result)
        tracklet = _tracklet_by_id(prepared.tracking.tracklets, actor)
        if actor is None or tracklet is None:
            return
        started = time.monotonic()
        prepared.retry_crops = self._crop_selector.select_and_build_sheet(
            tracklet=tracklet,
            frames=frames,
            max_crops=ctx.request.analysis_options.pass2_max_crops_per_track,
            selection_context=self._crop_selection_context(prepared, tracklet, ctx),
        )
        prepared.timings.crop_selection_sec += time.monotonic() - started
        prepared.retry_actor = actor if prepared.retry_crops is not None else None

    @staticmethod
    def _crop_selection_context(
        prepared: _PreparedEvent,
        tracklet: Tracklet,
        ctx: _Pass2Context,
    ) -> CropSelectionContext:
        """Collect the event evidence used to filter and rank crops of ``tracklet``."""
        analysis = ctx.analysis
        profile = analysis.profile
        tracklets = prepared.tracking.tracklets if prepared.tracking else []
        return CropSelectionContext(
            event_time_sec=prepared.matching_time_sec,
            geometry=profile.cap_zone_geometry,
            expected_color=profile.expected_actor_cap_color(
                prepared.candidate.definition.event_definition_id, analysis.tracked_cap_color_hint
            ),
            opponent_color=analysis.hints.opponent_cap_color_hint,
            tracked_color=analysis.tracked_cap_color_hint,
            goalkeeper_color=profile.goalkeeper_cap_color,
            other_tracklets=tuple(t for t in tracklets if t.track_id != tracklet.track_id),
        )

    # -------------------------------------------------------- Pass 2 / Phase B

    def _run_phase_b(
        self,
        prepared: list[_PreparedEvent],
        ctx: _Pass2Context,
        state: _CapBreakerState,
        progress: ProgressTracker,
    ) -> list[_CapOutcome]:
        """Resolve cap numbers for all prepared events of one batch.

        Operates on the full list of prepared Phase A items so a batched multi-event OCR call
        can replace the per-item ``resolve`` later without touching Phase A. A breaker trip
        never discards Phase A work: affected events keep their crops and get an explicit
        failure reason (or the local OCR fallback result).
        """

        def resolve(item: _PreparedEvent) -> _CapOutcome:
            try:
                outcome = self._resolve_cap(item, ctx, state)
                outcome = self._retry_cap_color(item, outcome, ctx, state)
                if ctx.on_event is not None:
                    ctx.on_event(self._event_record(item, outcome, ctx))
            finally:
                # Release the crop bundles as soon as the outcome is recorded; later stages only
                # need the outcome, so memory does not accumulate across a long match. Releasing
                # the runner-up bundle also makes a second retry of the event impossible.
                item.selected_crops = None
                item.retry_crops = None
            progress.advance("pass2_cap_resolution", _PHASE_B_PROGRESS_UNITS)
            return outcome

        return ordered_parallel_map(
            resolve,
            prepared,
            self._settings.pass2_phase_b_max_concurrency,
            before_task=lambda: self._check_cancelled(ctx.cancel_event),
        )

    def _resolve_cap(
        self,
        item: _PreparedEvent,
        ctx: _Pass2Context,
        state: _CapBreakerState,
    ) -> _CapOutcome:
        if item.selected_crops is None or ctx.skip_ocr:
            return _CapOutcome(failure_reason=item.failure_reason)

        started = time.monotonic()
        try:
            result, used_fallback = self._invoke_cap_resolver(item, item.selected_crops, ctx, state)
            outcome = _CapOutcome(
                cap_result=result,
                token_usage=result.token_usage,
                used_fallback=used_fallback,
            )
        except GeminiCallBlockedError as exc:
            state.block(exc.reason, exc.detail)
            outcome = _CapOutcome(
                failure_reason=failure_reason_for_breaker(exc.reason),
                blocked_by_breaker=True,
            )
        except Exception as exc:
            logger.warning("Cap resolution failed for event #%d: %s", item.event_index, exc)
            usage = getattr(exc, "token_usage", None)
            outcome = _CapOutcome(
                failure_reason=Pass2FailureReason.CAP_RESOLUTION_API_ERROR,
                token_usage=usage if isinstance(usage, GeminiTokenUsage) else None,
                warnings=[f"Event #{item.event_index} cap resolution failed: {exc}"],
            )
        outcome.elapsed_sec = time.monotonic() - started
        return outcome

    def _retry_cap_color(
        self,
        item: _PreparedEvent,
        outcome: _CapOutcome,
        ctx: _Pass2Context,
        state: _CapBreakerState,
    ) -> _CapOutcome:
        """Read the runner-up's cap once when the pick's reading failed the color guard (#208).

        At most one extra resolver call per event: this method is the only caller for the
        runner-up bundle, Phase B calls it once per event, and the bundle is released right
        after. ``--skip-ocr`` never reaches a resolver.
        """
        crops, actor = item.retry_crops, item.retry_actor
        if crops is None or actor is None:
            return outcome
        if not self._wants_color_retry(item, outcome.cap_result, ctx):
            return outcome
        started = time.monotonic()
        outcome.retry = self._run_cap_color_retry(item, crops, actor, ctx, state)
        outcome.elapsed_sec += time.monotonic() - started
        logger.info(
            "Pass 2 event #%d: cap color mismatch on the pick; retry on runner-up track %d: %s.",
            item.event_index,
            actor.track_id,
            outcome.retry.status,
        )
        return outcome

    @staticmethod
    def _wants_color_retry(
        item: _PreparedEvent, first: CapResolutionResult | None, ctx: _Pass2Context
    ) -> bool:
        """Whether the colors of the first reading ask for the crops of the runner-up."""
        if ctx.skip_ocr or item.retry_crops is None or item.retry_actor is None:
            return False
        return first is not None and reading_rejected(item.candidate, first, ctx.analysis)

    def _run_cap_color_retry(
        self,
        item: _PreparedEvent,
        crops: SelectedCrops,
        actor: RankedActor,
        ctx: _Pass2Context,
        state: _CapBreakerState,
    ) -> CapColorRetry:
        """One resolver call on the runner-up's crops; a failure keeps the first outcome."""
        try:
            result, _ = self._invoke_cap_resolver(
                item, crops, ctx, state, fallback_after_attempt=False
            )
        except GeminiCallBlockedError as exc:
            state.block(exc.reason, exc.detail)
            return CapColorRetry(actor, CapColorRetryStatus.FAILED, error=str(exc.reason))
        except Exception as exc:
            logger.warning("Cap color retry failed for event #%d: %s", item.event_index, exc)
            usage = getattr(exc, "token_usage", None)
            return CapColorRetry(
                actor,
                CapColorRetryStatus.FAILED,
                error=str(exc),
                token_usage=usage if isinstance(usage, GeminiTokenUsage) else None,
            )
        rejected = reading_rejected(item.candidate, result, ctx.analysis)
        status = CapColorRetryStatus.REJECTED if rejected else CapColorRetryStatus.ACCEPTED
        return CapColorRetry(actor, status, result, token_usage=result.token_usage)

    def _invoke_cap_resolver(
        self,
        item: _PreparedEvent,
        crops: SelectedCrops | None,
        ctx: _Pass2Context,
        state: _CapBreakerState,
        *,
        fallback_after_attempt: bool = True,
    ) -> tuple[CapResolutionResult, bool]:
        """Call the primary resolver, or the local fallback once the Gemini breaker is open.

        With ``fallback_after_attempt=False`` a failed primary call is re-raised instead of
        falling back, so the call makes at most one resolver call (the #208 retry bound).
        """
        assert crops is not None
        # What was read in advance is paid for, also if another batch job has failed.
        if state.reason is None or ctx.known_readings is not None:
            primary = ctx.known_readings or self._cap_resolver
            try:
                return self._call_resolver(primary, item, crops, ctx), False
            except GeminiCallBlockedError as exc:
                state.block(exc.reason, exc.detail)
                if self._fallback_cap_resolver is None or not fallback_after_attempt:
                    raise
        if self._fallback_cap_resolver is None:
            assert state.reason is not None
            raise GeminiCallBlockedError("pass2", state.reason, state.detail)
        fallback, pictures = self._fallback_cap_resolver, with_pictures(crops)
        with state.fallback_lock:
            return self._call_resolver(fallback, item, pictures, ctx), True

    @staticmethod
    def _call_resolver(
        resolver: BaseCapResolver,
        item: _PreparedEvent,
        crops: SelectedCrops,
        ctx: _Pass2Context,
    ) -> CapResolutionResult:
        allowed_caps = ctx.allowed_caps_for(item.candidate)
        return read_cap(resolver, crops, item.candidate, ctx.analysis, allowed_caps)

    @staticmethod
    def _fallback_summary(outcomes: list[_CapOutcome], events: list[DraftEvent]) -> list[str]:
        """Summarize breaker effects; ``events`` align with ``outcomes`` by index.

        Only events that ended up with a confirmed lineup count as resolved by the local OCR
        fallback: failed OCR attempts and cap-color rejections are not "resolved".
        """
        fallback_count = sum(
            1
            for outcome, event in zip(outcomes, events, strict=True)
            if outcome.used_fallback and event.match_lineup_id is not None
        )
        blocked = [outcome for outcome in outcomes if outcome.blocked_by_breaker]
        messages: list[str] = []
        if fallback_count:
            messages.append(
                f"Gemini Pass 2 stopped; {fallback_count} event(s) resolved "
                "with the local OCR fallback."
            )
        if blocked:
            reasons = ", ".join(sorted({str(outcome.failure_reason) for outcome in blocked}))
            messages.append(
                f"Gemini Pass 2 stopped; {len(blocked)} event(s) left unresolved ({reasons}). "
                "Phase A tracking results were preserved."
            )
        return messages

    # ------------------------------------------------------------ Draft events

    def _finish_event(
        self,
        item: _PreparedEvent,
        outcome: _CapOutcome,
        ctx: _Pass2Context,
        video_start_utc: datetime,
        counters: Pass2Counters,
        assist_decision: AssistScorerDecision | None = None,
    ) -> DraftEvent:
        """Resolve the lineup, build the draft event, and record debug data and counters."""
        analysis = ctx.analysis
        cand = item.candidate
        expected_color = expected_cap_color(cand, analysis)
        lineup = resolve_attribution(
            self._attribution_inputs(item, outcome, ctx),
            self._lineup_matcher,
            analysis,
            ctx.request.analysis_options.min_cap_confidence,
        )
        lineup = self._apply_guardrails(lineup, item, ctx, assist_decision)
        # A retry only runs after the first reading failed the cap color guard.
        color_rejected = lineup.gate_outcomes.get(REVIEW_OCR_CAP_COLOR_MISMATCH, False)
        counters.record_event(
            item.match_result,
            color_rejected or outcome.retry is not None,
            MIN_BALL_DETECTIONS,
        )
        counters.record_retry(outcome.retry)
        if ctx.debug_dir is not None:
            guardrails = self._guardrail_debug(item, assist_decision)
            self._write_event_json(
                item, outcome, lineup, expected_color, ctx, guardrails=guardrails
            )
        is_lead_to_goal = item.event_index in ctx.lead_to_goal_indices
        return self._build_draft_event(cand, lineup, video_start_utc, is_lead_to_goal)

    def _apply_guardrails(
        self,
        lineup: LineupMatchOutcome,
        item: _PreparedEvent,
        ctx: _Pass2Context,
        assist_decision: AssistScorerDecision | None,
    ) -> LineupMatchOutcome:
        """Apply the review-only guardrails of #207 that need more than the event's own pick.

        A shot flying away from its target goal and an assist that resolved to its scorer both
        go to review. The flagged assist's candidates are the team lineup without the scorer:
        its cap reading came from the scorer's crops.
        """
        shot = item.shot_direction
        if shot is not None and shot.inconsistent:
            lineup = flag_for_review(lineup, REVIEW_SHOT_DIRECTION_INCONSISTENT)
        if assist_decision is None or not assist_decision.flagged:
            return lineup
        candidates = self._lineup_matcher.lineup_candidates(
            item.candidate, ctx.analysis, assist_decision.scorer_caps
        )
        return flag_for_review(lineup, REVIEW_ASSIST_SAME_AS_SCORER, candidates)

    @staticmethod
    def _guardrail_debug(
        item: _PreparedEvent, assist_decision: AssistScorerDecision | None
    ) -> dict[str, object] | None:
        """The #207 guardrail decisions for the debug record; ``None`` when none applied."""
        guardrails: dict[str, object] = {}
        if item.shot_direction is not None:
            guardrails["shotDirection"] = item.shot_direction.to_debug_dict()
        if assist_decision is not None:
            guardrails["assistScorer"] = assist_decision.to_debug_dict()
        return guardrails or None

    @staticmethod
    def _attribution_inputs(
        item: _PreparedEvent, outcome: _CapOutcome, ctx: _Pass2Context
    ) -> AttributionInputs:
        """Collect what the lineup decision of one event is based on.

        An accepted cap color retry (#208) replaces the rejected reading of the first pick.
        """
        retry = outcome.retry
        is_color_retry = retry is not None and retry.accepted
        failure: Pass2FailureReason | None = None
        actor: ActorEvidence | None = None
        if is_color_retry:
            cap_result = retry.cap_result
            actor = ActorEvidence(retry.actor.score, retry.actor.team_class)
        else:
            cap_result = outcome.cap_result
            failure = item.failure_reason or outcome.failure_reason
            ball = item.actor_ball_evidence
            if item.actor_match_score is not None:
                actor = ActorEvidence(
                    item.actor_match_score,
                    item.actor_team_class or TeamClass.UNKNOWN,
                    item.actor_runner_up_margin,
                    ball.present if ball is not None else None,
                )
        return AttributionInputs(
            candidate=item.candidate,
            cap_result=cap_result,
            actor=actor,
            has_spatial_hint=item.has_spatial_hint,
            actor_match_tied=item.actor_match_tied,
            cap_ambiguous=item.cap_ambiguous,
            failure_reason=str(failure) if failure is not None else None,
            conflicting_event_nearby=item.event_index in ctx.conflict_indices,
            is_color_retry=is_color_retry,
        )

    @classmethod
    def _event_record(
        cls, item: _PreparedEvent, outcome: _CapOutcome, ctx: _Pass2Context
    ) -> Pass2EventRecord:
        """Everything a caller needs to attribute the event again without its frames."""
        sheet, retry_sheet = item.selected_crops, item.retry_crops
        was_retried = outcome.retry is not None and retry_sheet is not None
        return Pass2EventRecord(
            inputs=cls._attribution_inputs(item, outcome, ctx),
            shot_direction_inconsistent=(
                item.shot_direction is not None and item.shot_direction.inconsistent
            ),
            crop_sheet_jpeg=sheet.contact_sheet_jpeg if sheet is not None else None,
            retry_crop_sheet_jpeg=retry_sheet.contact_sheet_jpeg if was_retried else None,
        )

    @staticmethod
    def _write_event_json(
        item: _PreparedEvent,
        outcome: _CapOutcome,
        lineup: LineupMatchOutcome,
        expected_color: str | None,
        ctx: _Pass2Context,
        goalkeeper_attribution: dict[str, object] | None = None,
        guardrails: dict[str, object] | None = None,
    ) -> None:
        failure = item.failure_reason or outcome.failure_reason
        record = Pass2DebugRecord(
            event_index=item.event_index,
            video_time_sec=item.candidate.video_time_sec,
            event_name=item.candidate.definition.name,
            failure_reason=str(failure) if failure is not None else None,
            match_result=item.match_result,
            matched_summary=item.matched_summary,
            crop_report=item.crop_report,
            cap_result=outcome.cap_result,
            expected_cap_color=expected_color,
            opponent_cap_color=ctx.analysis.hints.opponent_cap_color_hint,
            gate_outcomes=lineup.gate_outcomes,
            review_reasons=lineup.review_reasons,
            goalkeeper_attribution=goalkeeper_attribution,
            guardrails=guardrails,
            cap_color_retry=outcome.retry.to_debug_dict() if outcome.retry else None,
        )
        if ctx.debug_dir is not None:
            write_event_json(ctx.debug_dir, item.event_index, build_event_payload(record))

    @staticmethod
    def _attribution_summary(counters: Pass2Counters, debug_dir: Path | None) -> list[str]:
        """Log the per-job counters, persist them in the debug dir, and return any warning."""
        logger.info(counters.summary_line())
        if debug_dir is not None:
            write_summary_json(debug_dir, counters)
        return [counters.summary_line()] if counters.needs_warning() else []

    @staticmethod
    def _build_draft_event(
        cand: Pass1EventCandidate,
        lineup: LineupMatchOutcome,
        video_start_utc: datetime,
        is_lead_to_goal: bool = False,
    ) -> DraftEvent:
        return DraftEvent(
            id=cand.event_id,
            event_definition_id=cand.definition.event_definition_id,
            prompt_code=cand.definition.prompt_code,
            event_name=cand.definition.name,
            is_positive=cand.definition.is_positive,
            is_shot=cand.definition.is_shot,
            period_number=cand.period_number,
            video_time_sec=cand.video_time_sec,
            event_timestamp=to_utc_timestamp(video_start_utc, cand.video_time_sec),
            is_lead_to_goal=is_lead_to_goal,
            match_lineup_id=lineup.match_lineup_id,
            resolved_cap_number=lineup.resolved_cap_number,
            candidate_lineup_ids=lineup.candidate_lineup_ids,
            actor_bbox_normalized=cand.actor_bbox_normalized,
            pool_zone_hint=cand.pool_zone_hint,
            event_confidence=round(cand.confidence, 4),
            cap_confidence=lineup.cap_confidence,
            needs_review=lineup.needs_review,
            review_reasons=list(lineup.review_reasons),
        )

    @staticmethod
    def _color_checked_cap(
        candidate: Pass1EventCandidate, outcome: _CapOutcome, ctx: _Pass2Context
    ) -> CapResolutionResult | None:
        """The cap reading, or ``None`` when the cap color guard rejects it (#207).

        A rejected reading is not the actor's cap, so the assist-scorer comparison falls back to
        the boxes instead of matching on it.
        """
        cap = outcome.cap_result
        if cap is None or reading_rejected(candidate, cap, ctx.analysis):
            return None
        return cap

    @staticmethod
    def _check_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise JobCancelledError("Analysis job was cancelled.")

    @staticmethod
    def _report(
        callback: Callable[[str, int], None] | None,
        stage: str,
        progress: int,
    ) -> None:
        if callback is not None:
            callback(stage, progress)


def _log_role_window(
    prepared: _PreparedEvent,
    window: Pass2Window,
    default: Pass2Window,
    frame_count: int,
    sample_fps: float,
) -> None:
    """Log the frames a role window extracted and its delta to the default window (#205)."""
    delta = round((window.span_sec - default.span_sec) * sample_fps)
    candidate = prepared.candidate
    logger.info(
        "Pass 2 event #%d (%s at %.1fs): role window [-%.1fs, +%.1fs] extracted %d frame(s), "
        "%+d vs. the +-%.1fs default window.",
        prepared.event_index,
        candidate.definition.short_name,
        candidate.video_time_sec,
        window.before_sec,
        window.after_sec,
        frame_count,
        delta,
        default.before_sec,
    )


def _tracklet_by_id(tracklets: Sequence[Tracklet], actor: RankedActor | None) -> Tracklet | None:
    """The tracklet of ``actor``; ``None`` without an actor or when it is not in the window."""
    if actor is None:
        return None
    return next((t for t in tracklets if t.track_id == actor.track_id), None)


def _retry_identity(
    item: _PreparedEvent, outcome: _CapOutcome, min_confidence: float
) -> ActorIdentity | None:
    """The accepted cap color retry's tracklet and reading (#208); ``None`` without one."""
    retry = outcome.retry
    if retry is None or not retry.accepted or item.tracking is None:
        return None
    tracklet = _tracklet_by_id(item.tracking.tracklets, retry.actor)
    if tracklet is None:
        return None
    cap = confident_cap(retry.cap_result, min_confidence)
    return ActorIdentity(tracklet.track_id, tracklet_boxes(tracklet), cap)
