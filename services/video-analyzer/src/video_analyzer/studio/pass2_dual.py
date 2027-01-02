"""Pass 2 of Match Studio: tracks the acting players and reads their caps, team by team.

The tracking itself is the one of the single-team pipeline. Here it runs on the review video, cuts
the cap crops from the source clips and keeps everything that a later attribution needs.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from functools import cached_property
from pathlib import Path
from uuid import UUID, uuid4

from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector
from video_analyzer.detectors.factory import DetectorFactory
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.pass2.cap_resolver import (
    BaseCapResolver,
    GeminiCropGridCapResolver,
    raw_response_of,
)
from video_analyzer.pass2.event_attribution import Pass2EventRecord
from video_analyzer.pass2.failure_reasons import REVIEW_ASSIST_SAME_AS_SCORER
from video_analyzer.pass2.lineup_matcher import ActorEvidence
from video_analyzer.pipeline.factory import assemble_replay_orchestrator, build_cap_resolvers
from video_analyzer.pipeline.orchestrator import (
    PASS2_PROGRESS_BASE,
    PASS2_PROGRESS_SPAN,
    Pass2ReplayJob,
    Pass2ReplayOutcome,
    VideoAnalysisOrchestrator,
)
from video_analyzer.pipeline.progress import ProgressCallback
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.schemas.request import AnalyzeJobRequest, VideoSource
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.batch_session import StudioBatchSession
from video_analyzer.studio.draft_entry import DraftEntry, candidate_of, index_catalog
from video_analyzer.studio.draft_models import (
    SOURCE_VISUAL,
    StudioActorEvidence,
    StudioEventEvidence,
)
from video_analyzer.studio.loupe import StudioLoupe
from video_analyzer.studio.native_crops import NativeCropSelector
from video_analyzer.studio.pass2_batch import BatchCapReader
from video_analyzer.studio.project_files import crop_sheet_name
from video_analyzer.studio.project_models import StudioSegmentMap
from video_analyzer.studio.protocol_models import TeamSide

_ROBOFLOW_PROVIDER = "roboflow"

CapResolvers = Sequence[BaseCapResolver | None]
"""The cap resolver and its fallback, if there is one."""


@dataclass(frozen=True, slots=True)
class DualPass2Job:
    """The events whose players have to be found.

    Attributes:
        video_path: Review video of the project.
        segment_map: Tells which source clip a moment of the review video comes from.
        contexts: View of every analysed team.
        entries: All events of the draft; what is found is written into them.
        video_start_utc: Time of the first frame of the review video.
        crop_sheets: Empty folder for the crop sheets.
        cancel_event: Stops the work between two events.
        progress_callback: Receives the progress.
        batches: Batch jobs to use instead of single requests, if the caps are read by Gemini.
    """

    video_path: Path
    segment_map: StudioSegmentMap
    contexts: Mapping[TeamSide, AnalysisContext]
    entries: Sequence[DraftEntry]
    video_start_utc: datetime
    crop_sheets: Path
    cancel_event: threading.Event
    progress_callback: ProgressCallback | None = None
    batches: StudioBatchSession | None = None


@dataclass(slots=True)
class DualPass2Report:
    """What the draft tells about Pass 2 besides its events."""

    windows_processed: int = 0
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timings_sec: dict[str, float] = field(default_factory=dict)

    def add(self, side: TeamSide, outcome: Pass2ReplayOutcome) -> None:
        """Add the numbers of one team."""
        self.windows_processed += outcome.windows_processed
        self.usages += outcome.usages
        self.warnings += [f"{side.capitalize()} team: {warning}" for warning in outcome.warnings]
        for name, seconds in outcome.timings.items():
            self.timings_sec[name] = round(self.timings_sec.get(name, 0.0) + seconds, 3)


class DualPass2:
    """Finds the acting players of both teams in the review video."""

    def __init__(
        self,
        settings: Settings,
        ffmpeg: FFmpegClient,
        create_detector: Callable[[Settings], BaseObjectDetector] = DetectorFactory.create,
        create_resolvers: Callable[[Settings], CapResolvers] = build_cap_resolvers,
    ) -> None:
        """Create the stage; the detector and the resolvers are only loaded when they are needed.

        Args:
            settings: Service settings.
            ffmpeg: Extracts the frames and the crops.
            create_detector: Loads the object detector.
            create_resolvers: Creates the cap resolver and its fallback.
        """
        self._settings = settings
        self._ffmpeg = ffmpeg
        self._create_detector = create_detector
        self._create_resolvers = create_resolvers
        # The windows of the review video and the crops of the source clips share the decoders.
        decoders = settings.ffmpeg_extraction_max_concurrency
        self._decoder_slots = threading.BoundedSemaphore(decoders)
        self._loupe = StudioLoupe(
            ffmpeg,
            decoders,
            # Every thread of Pass 2 cuts crops, and the Loupe turns away whoever finds no place.
            max_waiting_crops=settings.pass2_phase_a_max_concurrency,
            decoder_slots=self._decoder_slots,
        )

    @cached_property
    def _detector(self) -> BaseObjectDetector:
        return self._create_detector(self._settings)

    @cached_property
    def _resolvers(self) -> CapResolvers:
        return self._create_resolvers(self._settings)

    @property
    def unavailable_reason(self) -> str | None:
        """Why the detector cannot be used with the current settings; ``None`` if it can."""
        settings = self._settings
        is_remote = settings.detector_provider.strip().lower() == _ROBOFLOW_PROVIDER
        if is_remote and not settings.roboflow_api_key.strip():
            return "ROBOFLOW_API_KEY is not configured; only an analysis with skipPass2 can run."
        return None

    def load(self) -> None:
        """Load the detector and check the resolver, so that wrong settings fail before paid calls.

        Raises:
            RuntimeError: A model or its library is missing.
            ValueError: The settings name an unknown provider.
        """
        self._detector.warmup()
        resolver = self._resolvers[0]
        if resolver is not None:
            resolver.ensure_available()

    def detector_info(self) -> dict[str, str]:
        """Return the provider and the model of the object detector."""
        return self._detector.provider_info()

    def run(self, job: DualPass2Job) -> DualPass2Report:
        """Track the players of all events that are still without one.

        Raises:
            FFmpegCancelledError: ``job.cancel_event`` was set.
            GeminiBatchCancelledError: The same, noticed while waiting for a batch job.
            JobCancelledError: The same, noticed between two events.
        """
        report = DualPass2Report()
        wanted = {
            side: entries
            for side, context in job.contexts.items()
            if (entries := [e for e in job.entries if _is_wanted(e, side, context)])
        }
        if not wanted:
            return report
        resolver = self._resolvers[0]
        if job.batches is not None and isinstance(resolver, GeminiCropGridCapResolver):
            reader = BatchCapReader(resolver, job.batches, self.detector_info())
            outcomes = self._orchestrator(job).replay_pass2_together(
                [_replay_of(job, side, entries, None) for side, entries in wanted.items()],
                reader,
                job.progress_callback,
            )
            report.warnings += reader.warnings
        else:
            outcomes = self._run_team_by_team(job, wanted)
        for (side, entries), outcome in zip(wanted.items(), outcomes, strict=True):
            _note_doubtful_assists(entries, outcome)
            report.add(side, outcome)
        return report

    def _run_team_by_team(
        self, job: DualPass2Job, wanted: Mapping[TeamSide, Sequence[DraftEntry]]
    ) -> list[Pass2ReplayOutcome]:
        orchestrator = self._orchestrator(job)
        total, done = sum(len(entries) for entries in wanted.values()), 0
        outcomes: list[Pass2ReplayOutcome] = []
        for side, entries in wanted.items():
            progress = _share_of(job.progress_callback, done / total, len(entries) / total)
            outcomes.append(orchestrator.replay_pass2(_replay_of(job, side, entries, progress)))
            done += len(entries)
        return outcomes

    def _orchestrator(self, job: DualPass2Job) -> VideoAnalysisOrchestrator:
        crop_selector = NativeCropSelector(self._loupe, job.segment_map, job.cancel_event)
        orchestrator, _ = assemble_replay_orchestrator(
            self._settings,
            self._ffmpeg,
            self._detector,
            self._resolvers,
            crop_selector,
            self._decoder_slots,
        )
        return orchestrator


def _is_wanted(entry: DraftEntry, side: TeamSide, context: AnalysisContext) -> bool:
    return entry.event.team_side == side and _is_open(entry, context)


def _is_open(entry: DraftEntry, context: AnalysisContext) -> bool:
    """Tell whether the video can answer who performed an event, and nothing else has."""
    event, profile = entry.event, context.profile
    return (
        event.video_time_sec is not None
        and entry.evidence.protocol_lineup_id is None
        and not event.is_team_event
        and not profile.is_strict_goalkeeper_event(event.event_definition_id)
        and _can_be_found(entry, profile)
    )


def _can_be_found(entry: DraftEntry, profile: SportProfile) -> bool:
    """Without the box of the player only the ball can lead to that player."""
    event = entry.event
    is_seen_with_ball = event.source == SOURCE_VISUAL and profile.is_ball_action_event(
        event.event_definition_id
    )
    return event.actor_bbox_normalized is not None or is_seen_with_ball


def _replay_of(
    job: DualPass2Job,
    side: TeamSide,
    entries: Sequence[DraftEntry],
    progress: ProgressCallback | None,
) -> Pass2ReplayJob:
    context = job.contexts[side]
    catalog = index_catalog(context.event_catalog)
    positions = {entry.event.id: index for index, entry in enumerate(entries)}
    # A goal whose scorer is known is not tracked, so it cannot be compared with its assist.
    causes = [i for i, entry in enumerate(entries) if entry.event.leads_to_event_id in positions]
    return Pass2ReplayJob(
        video_path=job.video_path,
        request=AnalyzeJobRequest(
            job_id=uuid4(),
            match_id=context.snapshot.match.id,
            tracked_team_id=context.tracked_team.id,
            video_source=VideoSource(kind="local_path", local_path=str(job.video_path)),
            video_start_utc=job.video_start_utc,
            match_snapshot=context.snapshot,
            runtime_hints=context.hints,
        ),
        candidates=[candidate_of(entry, catalog) for entry in entries],
        video_start_utc=job.video_start_utc,
        debug_dir=None,
        lead_to_goal_causes=frozenset(causes),
        progress_callback=progress,
        cancel_event=job.cancel_event,
        on_event=_EvidenceRecorder(entries, job.crop_sheets),
    )


def _share_of(
    callback: ProgressCallback | None, first: float, share: float
) -> ProgressCallback | None:
    """Let one team only fill its part of the progress of Pass 2."""
    if callback is None:
        return None

    def report(stage: str, percent: int) -> None:
        done = (percent - PASS2_PROGRESS_BASE) / PASS2_PROGRESS_SPAN
        callback(stage, PASS2_PROGRESS_BASE + int((first + done * share) * PASS2_PROGRESS_SPAN))

    return report


class _EvidenceRecorder:
    """Writes what Pass 2 saw into the evidence of the events, and saves the crop sheets.

    It is called from several threads, but only once per event.
    """

    def __init__(self, entries: Sequence[DraftEntry], crop_sheets: Path) -> None:
        self._entries = {entry.event.id: entry for entry in entries}
        self._crop_sheets = crop_sheets

    def __call__(self, record: Pass2EventRecord) -> None:
        entry = self._entries[record.inputs.candidate.event_id]
        _note(entry.evidence, record)
        event = entry.event
        event.has_crop_sheet = self._save(event.id, record.crop_sheet_jpeg, is_retry=False)
        event.has_retry_crop_sheet = self._save(
            event.id, record.retry_crop_sheet_jpeg, is_retry=True
        )

    def _save(self, event_id: UUID, jpeg: bytes | None, *, is_retry: bool) -> bool:
        if jpeg is None:
            return False
        (self._crop_sheets / crop_sheet_name(event_id, is_retry=is_retry)).write_bytes(jpeg)
        return True


def _note(evidence: StudioEventEvidence, record: Pass2EventRecord) -> None:
    inputs = record.inputs
    evidence.has_spatial_hint = inputs.has_spatial_hint
    evidence.actor_match_tied = inputs.actor_match_tied
    evidence.cap_ambiguous = inputs.cap_ambiguous
    evidence.failure_reason = inputs.failure_reason
    evidence.is_color_retry = inputs.is_color_retry
    evidence.shot_direction_inconsistent = record.shot_direction_inconsistent
    evidence.actor = _actor_evidence(inputs.actor)
    if inputs.cap_result is not None:
        evidence.observed_cap_color = inputs.cap_result.observed_cap_color
        evidence.raw_response = raw_response_of(inputs.cap_result)


def _actor_evidence(actor: ActorEvidence | None) -> StudioActorEvidence | None:
    if actor is None:
        return None
    return StudioActorEvidence(
        match_score=actor.match_score,
        team_class=actor.team_class,
        runner_up_margin=actor.runner_up_margin,
        has_ball_evidence=actor.has_ball_evidence,
    )


def _note_doubtful_assists(entries: Sequence[DraftEntry], outcome: Pass2ReplayOutcome) -> None:
    """Keep the verdict that an assist was tracked to its scorer; it needs both tracks."""
    for entry, event in zip(entries, outcome.events, strict=True):
        entry.evidence.assist_same_as_scorer = REVIEW_ASSIST_SAME_AS_SCORER in event.review_reasons
