"""The dual-team analysis of a project, from the review video to the draft."""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from uuid import uuid4

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import GeminiJobScope, job_scope
from video_analyzer.media.ffmpeg_client import FFmpegClient, VideoProbeResult
from video_analyzer.pass1.models import GoalSide, Pass1AnchorCandidate
from video_analyzer.pipeline.budget_scaling import scale_job_limits
from video_analyzer.pipeline.model_metadata import build_model_metadata
from video_analyzer.pipeline.orientation import ORIENTATION_UNRESOLVED, opposite_side
from video_analyzer.pipeline.progress import ProgressCallback
from video_analyzer.pipeline.timestamp_aligner import resolve_video_start_utc, to_utc_timestamp
from video_analyzer.schemas.draft import VideoMetadata
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.studio.aligned_match import (
    AlignedMatch,
    Placement,
    drop_dead_time_events,
    match_without_protocol,
)
from video_analyzer.studio.attribution import StudioAttributor
from video_analyzer.studio.batch_session import StudioBatchSession
from video_analyzer.studio.draft_assembly import DraftAssembler
from video_analyzer.studio.draft_entry import DraftEntry
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalysisEvidence,
    StudioAnalyzeRequest,
    StudioCapColors,
    StudioDraftDiagnostics,
    StudioDraftTimeAnchor,
)
from video_analyzer.studio.dual_vision import GeminiDualPass1Analyzer
from video_analyzer.studio.errors import StudioReviewNotReadyError
from video_analyzer.studio.match_clock import MatchPeriods, clocks_of_draft
from video_analyzer.studio.pass1_cache import Pass1Cache
from video_analyzer.studio.pass1_dual import (
    CHUNKS_DIRNAME,
    DualPass1,
    DualPass1Job,
    PhysicalTimeline,
    analysed_sides,
    check_cancelled,
    resolve_cap_colors,
)
from video_analyzer.studio.pass2_dual import DualPass2, DualPass2Job, DualPass2Report
from video_analyzer.studio.project_models import StudioProject, StudioSegmentMap
from video_analyzer.studio.project_store import analysis_inputs
from video_analyzer.studio.protocol_aligner import align_protocol
from video_analyzer.studio.protocol_models import HOME, WHITE, TeamSide
from video_analyzer.studio.protocol_refiner import (
    ProtocolRefiner,
    RefinementJob,
    RefinementReport,
)
from video_analyzer.studio.protocol_timeline import period_duration_seconds
from video_analyzer.studio.provider_errors import redact_provider_keys
from video_analyzer.studio.team_context import team_context
from video_analyzer.usage import build_gemini_usage_diagnostics, usage_by_model

_CROP_SHEETS_DIRNAME = "crop_sheets"
_TIMING_DECIMALS = 3
_CONFIDENCE_DECIMALS = 4

_STALE_REVIEW_WARNING = (
    "The clips changed after the review video was made; stitch and analyze the project again to "
    "see all of them."
)
_ORIENTATION_WARNING = (
    f"{ORIENTATION_UNRESOLVED}: it is not known which team defends which goal, so shots and goals "
    "at the wrong end of the pool cannot be detected; period1HomeDefendedSide tells it."
)


@dataclass(frozen=True, slots=True)
class StudioAnalysisJob:
    """One analysis of a project.

    Attributes:
        project: Project as it was when the analysis started.
        request: Options of the user.
        review_video: Stitched review video of the project.
        work_dir: Empty folder for the files of the analysis.
        cancel_event: Stops the analysis.
        on_progress: Receives the stage and the progress in percent.
        pass1_cache: Pass 1 answers of an analysis of the project that has not finished.
        batches: Gemini batch jobs to use instead of single requests.
        started: When the analysis started, on the monotonic clock.
    """

    project: StudioProject
    request: StudioAnalyzeRequest
    review_video: Path
    work_dir: Path
    cancel_event: threading.Event
    on_progress: ProgressCallback
    pass1_cache: Pass1Cache | None = None
    batches: StudioBatchSession | None = None
    started: float = field(default_factory=time.monotonic)

    @property
    def crop_sheets(self) -> Path:
        """Folder for the crop sheets of the events."""
        return self.work_dir / _CROP_SHEETS_DIRNAME


@dataclass(frozen=True, slots=True)
class StudioAnalysisResult:
    """A new draft, and what its attributions are based on."""

    draft: StudioAnalysisDraft
    evidence: StudioAnalysisEvidence


@dataclass(slots=True)
class StudioFindings:
    """What the stages of one analysis found out, before it is told who the players are."""

    colors: StudioCapColors
    contexts: Mapping[TeamSide, AnalysisContext]
    video: VideoMetadata
    timeline: PhysicalTimeline
    match: AlignedMatch
    entries: list[DraftEntry]
    refinement: RefinementReport = field(default_factory=RefinementReport)
    pass2: DualPass2Report = field(default_factory=DualPass2Report)
    detector_info: Mapping[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


class StudioAnalyzer:
    """Runs the stages of the dual-team analysis one after the other."""

    def __init__(
        self,
        settings: Settings,
        ffmpeg: FFmpegClient,
        pass1: DualPass1,
        pass2: DualPass2,
        refiner: ProtocolRefiner | None = None,
    ) -> None:
        """Create the analyzer.

        Args:
            settings: Supplies the Gemini limits and the names of the models.
            ffmpeg: Probes the review video.
            pass1: Finds the actions and the time anchors.
            pass2: Finds the acting players.
            refiner: Looks again for the protocol rows that Pass 1 did not see.
        """
        self._settings = settings
        self._ffmpeg = ffmpeg
        self._pass1 = pass1
        self._pass2 = pass2
        self._refiner = refiner

    @classmethod
    def from_settings(cls, settings: Settings, ffmpeg: FFmpegClient) -> Self:
        """Wire the analyzer with the models of the service; nothing is loaded or called yet."""
        vision = GeminiDualPass1Analyzer.from_settings(settings)
        return cls(
            settings,
            ffmpeg,
            DualPass1(ffmpeg, vision, settings.pass1_max_concurrency),
            DualPass2(settings, ffmpeg),
            ProtocolRefiner.from_settings(settings, ffmpeg),
        )

    def unavailable_reason(self, request: StudioAnalyzeRequest) -> str | None:
        """Tell why an analysis cannot run with the current settings; ``None`` if it can."""
        if request.skip_pass2:
            return self._pass1.unavailable_reason
        return self._pass1.unavailable_reason or self._pass2.unavailable_reason

    def redact(self, text: str) -> str:
        """Remove the API keys of the model providers from an error text."""
        return redact_provider_keys(text, self._settings)

    def analyze(self, job: StudioAnalysisJob) -> StudioFindings:
        """Watch the review video of a project and find the events of its teams.

        Everything that takes long happens here; :meth:`attribute` then makes the draft.

        Raises:
            FFmpegCancelledError: ``job.cancel_event`` was set.
            GeminiBatchCancelledError: The same, noticed while waiting for a batch job.
            JobCancelledError: The same, noticed during Pass 2.
            RuntimeError: A stage failed.
            StudioReviewNotReadyError: The project has no review video.
        """
        segment_map = job.project.stitch_state.segment_map
        if segment_map is None:
            raise StudioReviewNotReadyError("The project has no review video yet.")
        if not job.request.skip_pass2:
            job.on_progress("loading_models", 1)
            self._pass2.load()
        scope = GeminiJobScope(
            max_calls=self._settings.gemini_max_calls_per_job,
            max_cost_usd=self._settings.gemini_max_estimated_cost_usd,
        )
        with job_scope(scope):
            findings = self._watch(job, segment_map, scope)
            job.crop_sheets.mkdir()
            if not job.request.skip_pass2:
                self._find_players(job, segment_map, findings)
        check_cancelled(job.cancel_event)
        job.on_progress("attribution", 96)
        return findings

    def attribute(
        self, job: StudioAnalysisJob, findings: StudioFindings, latest: StudioProject
    ) -> StudioAnalysisResult:
        """Find the player of every event and make the draft.

        Args:
            job: The analysis.
            findings: What it has found.
            latest: Project as it is now. The user may have entered the players in the water
                while the analysis was running.

        Raises:
            FFmpegCancelledError: ``job.cancel_event`` was set.
        """
        draft = self._draft_of(job, findings, latest)
        draft.diagnostics.timings_sec["total"] = _elapsed(job.started)
        evidence = StudioAnalysisEvidence(
            draft_id=draft.draft_id, events=[entry.evidence for entry in findings.entries]
        )
        check_cancelled(job.cancel_event)
        return StudioAnalysisResult(draft, evidence)

    # ------------------------------------------------------------- stages

    def _watch(
        self, job: StudioAnalysisJob, segment_map: StudioSegmentMap, scope: GeminiJobScope
    ) -> StudioFindings:
        """Find the events of both teams and their times."""
        project, snapshot = job.project, job.project.studio_snapshot
        job.on_progress("probing_video", 2)
        probe = self._ffmpeg.probe(job.review_video, job.cancel_event)
        limits = scale_job_limits(self._settings, probe.duration_sec)
        scope.budget.raise_limits(max_calls=limits.max_calls, max_cost_usd=limits.max_cost_usd)
        colors = resolve_cap_colors(project, job.request.home_cap_color_hint)
        contexts = {side: team_context(snapshot, side, colors) for side in analysed_sides(project)}
        context = next(iter(contexts.values()))
        periods = MatchPeriods(segment_map)

        job.on_progress("pass1_chunking", 5)
        timeline = self._pass1.run(
            DualPass1Job(
                video_path=job.review_video,
                probe=probe,
                snapshot=snapshot,
                context=context,
                periods=periods,
                work_dir=job.work_dir,
                cancel_event=job.cancel_event,
                white_defended_side=_white_defended_side(job.request, colors),
                progress_callback=job.on_progress,
                segment_map=segment_map,
                cache=job.pass1_cache,
                batches=job.batches,
            )
        )
        job.on_progress("aligning_protocol", 52)
        match = _aligned(project, timeline, periods, context)
        refinement = self._refine(job, match, periods)
        drop_dead_time_events(match)
        video, warnings = _video_metadata(project, probe)
        if not timeline.orientation.is_resolved:
            warnings.append(_ORIENTATION_WARNING)
        assembler = DraftAssembler(project, colors, context, periods, video.video_start_utc)
        return StudioFindings(
            colors=colors,
            contexts=contexts,
            video=video,
            timeline=timeline,
            match=match,
            entries=assembler.assemble(match),
            refinement=refinement,
            warnings=warnings,
        )

    def _refine(
        self, job: StudioAnalysisJob, match: AlignedMatch, periods: MatchPeriods
    ) -> RefinementReport:
        """Look again for the protocol rows whose time is only estimated."""
        mezzanine = FFmpegClient.mezzanine_path(job.work_dir / CHUNKS_DIRNAME)
        if self._refiner is None or not match.rows or not mezzanine.is_file():
            return RefinementReport()
        return self._refiner.refine(
            match.rows,
            RefinementJob(
                mezzanine=mezzanine,
                mezzanine_fps=self._pass1.mezzanine_fps,
                periods=periods,
                work_dir=job.work_dir,
                cancel_event=job.cancel_event,
                batches=job.batches,
            ),
        )

    def _find_players(
        self, job: StudioAnalysisJob, segment_map: StudioSegmentMap, findings: StudioFindings
    ) -> None:
        findings.pass2 = self._pass2.run(
            DualPass2Job(
                video_path=job.review_video,
                segment_map=segment_map,
                contexts=findings.contexts,
                entries=findings.entries,
                video_start_utc=findings.video.video_start_utc,
                crop_sheets=job.crop_sheets,
                cancel_event=job.cancel_event,
                progress_callback=job.on_progress,
                batches=job.batches,
            )
        )
        findings.detector_info = self._pass2.detector_info()

    # ------------------------------------------------------------- draft

    def _draft_of(
        self, job: StudioAnalysisJob, findings: StudioFindings, latest: StudioProject
    ) -> StudioAnalysisDraft:
        project, teams = job.project, job.project.studio_snapshot.teams
        anchors = _draft_anchors(findings.match.anchors, findings.video.video_start_utc)
        current = _with_latest_choices(project, latest)
        report = StudioAttributor(current, findings.contexts, clocks_of_draft(anchors)).attribute(
            findings.entries
        )
        now = datetime.now(UTC)
        return StudioAnalysisDraft(
            draft_id=uuid4(),
            project_id=project.project_id,
            match_id=project.match_id,
            created_at=now,
            updated_at=now,
            mode=project.mode,
            single_team_side=project.single_team_side,
            home_team_id=teams.home.id,
            guest_team_id=teams.guest.id,
            cap_colors=findings.colors,
            stitch_id=project.stitch_state.stitch_id,
            video_metadata=findings.video,
            model_metadata=build_model_metadata(
                self._settings, findings.detector_info, skip_pass2=job.request.skip_pass2
            ),
            events=[entry.event for entry in findings.entries],
            time_anchors=anchors,
            off_camera_substitution_warnings=report.substitution_warnings,
            visual_substitution_hints=report.substitution_hints,
            unplaced_roster_hints=current.open_roster_hints,
            diagnostics=self._diagnostics_of(findings).with_attribution(
                [entry.event for entry in findings.entries], report.warnings
            ),
        )

    def _diagnostics_of(self, findings: StudioFindings) -> StudioDraftDiagnostics:
        timeline, match, pass2 = findings.timeline, findings.match, findings.pass2
        refinement = findings.refinement
        pass2_model = self._settings.gemini_pass2_model
        prices = self._settings.resolved_gemini_model_pricing
        warnings = [
            *findings.warnings,
            *timeline.warnings,
            *match.warnings,
            *refinement.warnings,
            *pass2.warnings,
        ]
        return StudioDraftDiagnostics(
            pass1_chunks_processed=timeline.chunk_count,
            pass1_cached_chunks=timeline.cached_chunk_count,
            pass1_raw_observation_count=timeline.observation_count,
            physical_event_count=len(timeline.events),
            pass2_windows_processed=pass2.windows_processed,
            protocol_matched_count=match.count(Placement.MATCHED),
            protocol_interpolated_count=match.count(Placement.INTERPOLATED),
            protocol_outside_coverage_count=match.count(Placement.OUTSIDE),
            protocol_refined_count=refinement.refined_count,
            protocol_dropped_false_goals=match.dropped_false_goals,
            protocol_dropped_visual_events=match.dropped_events,
            pruned_goal_stoppages=match.pruned_goal_stoppages,
            warnings=[self.redact(warning) for warning in warnings],
            timings_sec=timeline.timings_sec | refinement.timings_sec | pass2.timings_sec,
            gemini_usage=build_gemini_usage_diagnostics(
                pass1_model=self._settings.gemini_pass1_model,
                pass1_usages=timeline.usages,
                pass2_model=pass2_model,
                pass2_usages=pass2.usages,
                pricing_table=prices,
                verifier_model=refinement.model_name,
                verifier_usages=refinement.usages,
            ),
            pass2_runs=usage_by_model(pass2_model, pass2.usages, prices),
        )


def _white_defended_side(request: StudioAnalyzeRequest, colors: StudioCapColors) -> GoalSide | None:
    """Return the goal that the white team defends in period 1, if the user told it."""
    home_side = request.period1_home_defended_side
    if home_side is None or colors.color_of(HOME) == WHITE:
        return home_side
    return opposite_side(home_side)


def _aligned(
    project: StudioProject,
    timeline: PhysicalTimeline,
    periods: MatchPeriods,
    context: AnalysisContext,
) -> AlignedMatch:
    """Combine what was seen with the protocol, if there is one."""
    if project.protocol is None:
        return match_without_protocol(timeline, context.profile)
    nominal_sec = period_duration_seconds(project.studio_snapshot)
    # An error of the secretary must not keep a visual foul alive.
    protocol = project.protocol.model_copy(
        update={"unplaced_roster_hints": project.open_roster_hints}
    )
    return align_protocol(protocol, timeline, periods, nominal_sec, context.profile)


def _video_metadata(
    project: StudioProject, probe: VideoProbeResult
) -> tuple[VideoMetadata, list[str]]:
    """Return what the draft tells about the review video, and doubts about it."""
    start_utc, source, warnings = resolve_video_start_utc(
        project.studio_snapshot.match.scheduled_at, probe.duration_sec
    )
    if project.stitch_state.is_stale:
        warnings.append(_STALE_REVIEW_WARNING)
    metadata = VideoMetadata(
        duration_sec=round(probe.duration_sec, _TIMING_DECIMALS),
        width=probe.width,
        height=probe.height,
        fps=probe.fps,
        has_audio=probe.has_audio,
        video_start_utc=start_utc,
        video_start_utc_source=source,
    )
    return metadata, warnings


def _draft_anchors(
    anchors: Sequence[Pass1AnchorCandidate], video_start_utc: datetime
) -> list[StudioDraftTimeAnchor]:
    return [
        StudioDraftTimeAnchor(
            id=uuid4(),
            period_number=anchor.period_number,
            type=anchor.type,
            video_time_sec=anchor.video_time_sec,
            timestamp=to_utc_timestamp(video_start_utc, anchor.video_time_sec),
            confidence=round(anchor.confidence, _CONFIDENCE_DECIMALS),
            needs_review=anchor.needs_review,
            evidence=anchor.evidence,
            stoppage_reason=anchor.stoppage_reason,
        )
        for anchor in sorted(anchors, key=lambda anchor: anchor.video_time_sec)
    ]


def _with_latest_choices(analysed: StudioProject, latest: StudioProject) -> StudioProject:
    """Use what the user has entered since the start, if it fits the analysis.

    That is who was in the water or in goal, and which roster hints are errors.
    """
    return latest if analysis_inputs(latest) == analysis_inputs(analysed) else analysed


def _elapsed(started: float) -> float:
    return round(time.monotonic() - started, _TIMING_DECIMALS)
