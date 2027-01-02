"""Neutral Pass 1 of Match Studio: the match is watched once, for both teams.

The vision model only tells which cap color did what. :func:`project_action` then turns every
action into the events of the acting team and, if the action counts for both, of the other team.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from video_analyzer.media.ffmpeg_client import (
    FFmpegCancelledError,
    FFmpegClient,
    VideoChunk,
    VideoProbeResult,
)
from video_analyzer.pass1.models import GoalSide, Pass1AnchorCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.anchor_refinement import refine_segmented_anchors
from video_analyzer.pipeline.orientation import MatchOrientation
from video_analyzer.pipeline.orientation_stage import OrientationResolution, OrientationStage
from video_analyzer.pipeline.parallel import ordered_parallel_map
from video_analyzer.pipeline.progress import ProgressCallback, ProgressTracker
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.schemas.request import AnalysisOptions, MatchStudioSnapshot, RuntimeHints
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.batch_session import StudioBatchSession
from video_analyzer.studio.draft_models import StudioCapColors
from video_analyzer.studio.dual_prompt import build_dual_prompt
from video_analyzer.studio.dual_vision import (
    BaseDualPass1Analyzer,
    GeminiDualPass1Analyzer,
    PhysicalChunkResult,
)
from video_analyzer.studio.errors import StudioVisionModelError
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_batch import ask_in_batch
from video_analyzer.studio.pass1_cache import Pass1Cache, run_fingerprint
from video_analyzer.studio.physical_actions import (
    ACTION_RULES,
    PhysicalEvent,
    build_action_catalog,
)
from video_analyzer.studio.physical_timeline import (
    ChunkAnswer,
    MergedAnswers,
    build_physical_events,
    is_inferred,
    merge_answers,
    tell_teams,
)
from video_analyzer.studio.project_models import StudioProject, StudioSegmentMap
from video_analyzer.studio.protocol_models import (
    BLUE,
    GUEST,
    HOME,
    WHITE,
    CapColor,
    TeamSide,
    opposite_color,
)

logger = logging.getLogger(__name__)

CHUNKS_DIRNAME = "pass1_chunks"
"""Folder of the chunks and of the mezzanine they are cut from."""
_STAGE = "pass1_vlm"
_PROGRESS_FIRST_PERCENT = 10
_PROGRESS_SPAN_PERCENT = 40
_TIMING_DECIMALS = 3
_UNKNOWN_ORIENTATION = MatchOrientation.unresolved(None)


# --------------------------------------------------------------------- one look at the match


@dataclass(frozen=True, slots=True)
class DualPass1Job:
    """One review video to watch.

    Attributes:
        video_path: Review video of the project.
        probe: Its technical metadata.
        snapshot: Match data of both teams.
        context: Supplies the sport profile and the event catalog; its team does not matter.
        periods: Periods that the video shows.
        work_dir: Folder for temporary files.
        cancel_event: Stops the work between two requests.
        white_defended_side: Goal that the white team defends in period 1, if that is known.
        progress_callback: Receives the progress.
        segment_map: Clips that the video was made of; only the cache needs it.
        cache: Answers of an analysis that has not finished.
        batches: Batch jobs to use instead of single requests.
    """

    video_path: Path
    probe: VideoProbeResult
    snapshot: MatchStudioSnapshot
    context: AnalysisContext
    periods: MatchPeriods
    work_dir: Path
    cancel_event: threading.Event
    white_defended_side: GoalSide | None = None
    progress_callback: ProgressCallback | None = None
    segment_map: StudioSegmentMap | None = None
    cache: Pass1Cache | None = None
    batches: StudioBatchSession | None = None


@dataclass(slots=True)
class PhysicalTimeline:
    """Everything seen in the match, before it is told which team is which."""

    # In time order.
    events: list[PhysicalEvent]
    # Every recorded period has one start and one end.
    anchors: list[Pass1AnchorCandidate]
    # Goals of the white team.
    orientation: MatchOrientation = _UNKNOWN_ORIENTATION
    # Stoppages that were too short to be real; they say something about the goal before them.
    short_stoppages: list[Pass1AnchorCandidate] = field(default_factory=list)
    chunk_count: int = 0
    # Chunks whose answer came from the cache; they have no usage.
    cached_chunk_count: int = 0
    observation_count: int = 0
    usages: list[GeminiTokenUsage | None] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timings_sec: dict[str, float] = field(default_factory=dict)

    def orient(self, orientation: MatchOrientation, profile: SportProfile) -> None:
        """Tell the teams of the actions again, now that their goals are known better."""
        self.orientation = orientation
        tell_teams(self.events, orientation, profile)


class DualPass1:
    """Finds the actions of both teams and the time anchors in a review video."""

    def __init__(
        self,
        ffmpeg: FFmpegClient,
        analyzer: BaseDualPass1Analyzer,
        max_concurrency: int = 1,
        options: AnalysisOptions | None = None,
        orientation: OrientationStage | None = None,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._analyzer = analyzer
        self._max_concurrency = max_concurrency
        self._options = options or AnalysisOptions()
        self._orientation = orientation or OrientationStage(ffmpeg)

    @property
    def unavailable_reason(self) -> str | None:
        """Why the vision model cannot be used; ``None`` if it can."""
        return self._analyzer.unavailable_reason

    @property
    def mezzanine_fps(self) -> float:
        """Frame rate of the small copy of the video that the model watches."""
        return self._options.mezzanine_fps

    def run(self, job: DualPass1Job) -> PhysicalTimeline:
        """Watch the video in overlapping chunks and merge what was seen.

        Raises:
            FFmpegCancelledError: ``job.cancel_event`` was set.
            GeminiBatchCancelledError: The same, noticed while waiting for a batch job.
            RuntimeError: FFmpeg failed.
            StudioVisionModelError: The vision model gave no usable answer for a chunk.
        """
        profile = job.context.profile
        actions = build_action_catalog(job.context.event_catalog)
        timings: dict[str, float] = {}
        chunks = self._cut(job, timings)
        started = time.monotonic()
        cache = self._open_cache(job, len(chunks))
        answers = self._ask(job, chunks, actions, cache)
        timings["pass1Vlm"] = round(time.monotonic() - started, _TIMING_DECIMALS)
        merged = merge_answers(
            answers, actions, job.periods, self._options.min_event_confidence, profile
        )
        resolution = self._resolve_orientation(job, merged)
        events, duplicate_warnings = build_physical_events(merged, resolution.orientation, profile)
        refinement = refine_segmented_anchors(
            merged.anchors, [event.candidate for event in events], profile
        )
        return PhysicalTimeline(
            events=events,
            anchors=refinement.anchors,
            orientation=resolution.orientation,
            short_stoppages=refinement.plausibility.dropped,
            chunk_count=len(chunks),
            cached_chunk_count=cache.hits if cache is not None else 0,
            observation_count=merged.merged.raw_count,
            usages=[answer.token_usage for _, answer in answers],
            warnings=[
                *merged.warnings,
                *resolution.warnings,
                *duplicate_warnings,
                *refinement.warnings,
            ],
            timings_sec=timings,
        )

    def _cut(self, job: DualPass1Job, timings: dict[str, float]) -> list[VideoChunk]:
        options = self._options
        return self._ffmpeg.create_pass1_chunks(
            video_path=job.video_path,
            probe=job.probe,
            output_dir=job.work_dir / CHUNKS_DIRNAME,
            chunk_duration_sec=options.pass1_chunk_duration_sec,
            overlap_sec=options.pass1_overlap_sec,
            target_height=options.pass1_target_height,
            mezzanine_fps=options.mezzanine_fps,
            cancel_event=job.cancel_event,
            timings=timings,
        )

    def _open_cache(self, job: DualPass1Job, chunk_count: int) -> Pass1Cache | None:
        """Prepare the cache for exactly this video and these requests."""
        if job.cache is None or job.segment_map is None:
            return None
        try:
            fingerprint = run_fingerprint(
                job.video_path, job.probe, job.segment_map, self._request_identity()
            )
        except OSError as exc:
            logger.warning("Pass 1 works without its cache: %s", exc)
            return None
        job.cache.open(fingerprint, chunk_count)
        return job.cache

    def _request_identity(self) -> dict[str, str | int | float | None]:
        """Return what all answers depend on besides the video and the prompts."""
        options = self._options
        return {
            **self._analyzer.identity,
            "chunkDurationSec": options.pass1_chunk_duration_sec,
            "overlapSec": options.pass1_overlap_sec,
            "targetHeight": options.pass1_target_height,
            "mezzanineFps": options.mezzanine_fps,
        }

    def _answer(
        self, chunk: VideoChunk, prompt: str, cache: Pass1Cache | None
    ) -> PhysicalChunkResult:
        """Return the stored answer for a chunk, or ask the model and store what it says."""
        if cache is None:
            return self._analyzer.analyze(chunk, prompt)
        answer = cache.load(chunk, prompt)
        if answer is None:
            answer = self._analyzer.analyze(chunk, prompt)
            cache.save(chunk, prompt, answer)
        return answer

    def _ask(
        self,
        job: DualPass1Job,
        chunks: Sequence[VideoChunk],
        actions: Sequence[EventDefinition],
        cache: Pass1Cache | None,
    ) -> list[ChunkAnswer]:
        progress = ProgressTracker(
            job.progress_callback,
            _STAGE,
            len(chunks),
            _PROGRESS_FIRST_PERCENT,
            _PROGRESS_SPAN_PERCENT,
        )

        def prompt_for(chunk: VideoChunk) -> str:
            return build_dual_prompt(job.snapshot, job.context.profile, actions, job.periods, chunk)

        def ask(chunk: VideoChunk) -> ChunkAnswer:
            answer = self._answer(chunk, prompt_for(chunk), cache)
            progress.advance()
            return chunk, answer

        if job.batches is not None:
            if not isinstance(self._analyzer, GeminiDualPass1Analyzer):
                raise StudioVisionModelError("The vision model cannot answer batch jobs.")
            if job.progress_callback is not None:  # The first answer may take hours.
                job.progress_callback(_STAGE, _PROGRESS_FIRST_PERCENT)
            return ask_in_batch(
                self._analyzer,
                job.batches,
                [(chunk, prompt_for(chunk)) for chunk in chunks],
                cache,
                self._request_identity(),
                progress.advance,
            )
        return ordered_parallel_map(
            ask,
            chunks,
            self._max_concurrency,
            before_task=lambda: check_cancelled(job.cancel_event),
        )

    def _resolve_orientation(
        self, job: DualPass1Job, merged: MergedAnswers
    ) -> OrientationResolution:
        """Find out which goal the white team defends, with the means of the single-team run."""
        hints = RuntimeHints(
            tracked_cap_color_hint=WHITE,
            opponent_cap_color_hint=BLUE,
            period1_defended_side=job.white_defended_side,
        )
        return self._orientation.resolve(
            replace(job.context, hints=hints),
            merged.results,
            [anchor for anchor in merged.anchors if not is_inferred(anchor)],
            FFmpegClient.mezzanine_path(job.work_dir / CHUNKS_DIRNAME),
            # The recordings tell the periods, so their starts need no plausibility check.
            PeriodRules(nominal_period_sec=0.0),
            job.cancel_event,
        )


def check_cancelled(cancel_event: threading.Event) -> None:
    """Raise :class:`FFmpegCancelledError` if the analysis was cancelled."""
    if cancel_event.is_set():
        raise FFmpegCancelledError("The analysis was cancelled.")


# --------------------------------------------------------------------- both teams


def resolve_cap_colors(project: StudioProject, home_hint: CapColor | None) -> StudioCapColors:
    """Tell which team wears which caps: the protocol knows it best, then the user.

    Args:
        project: Its protocol, if there is one, names the cap colors.
        home_hint: Cap color of the home team as entered by the user.
    """
    if project.protocol is not None:
        mapping = project.protocol.cap_color_mapping
        return StudioCapColors(
            home_cap_color=mapping.home_cap_color,
            guest_cap_color=mapping.guest_cap_color,
            source="protocol",
        )
    home_color = home_hint or WHITE
    return StudioCapColors(
        home_cap_color=home_color,
        guest_cap_color=opposite_color(home_color),
        source="hint" if home_hint is not None else "default_home_white",
    )


@dataclass(frozen=True, slots=True)
class TeamView:
    """What an action is for one of the teams."""

    side: TeamSide
    definition: EventDefinition
    is_acting: bool
    # Player of this team who took part in the action, if the video shows that player.
    bbox: list[float] | None = None


def analysed_sides(project: StudioProject) -> tuple[TeamSide, ...]:
    """Return the teams whose events the draft contains."""
    return (HOME, GUEST) if project.single_team_side is None else (project.single_team_side,)


def project_action(
    event: PhysicalEvent,
    colors: StudioCapColors,
    catalog: Mapping[EventDefinitionId, EventDefinition],
    sides: Sequence[TeamSide] = (HOME, GUEST),
) -> list[TeamView]:
    """Turn an action into the events of both teams.

    Args:
        event: Action seen in the video.
        colors: Cap colors of the teams.
        catalog: Event definitions of the match; an event without one is left out.
        sides: Teams of interest.

    Returns:
        The event of the acting team first, then the one of the other team if the action counts
        for both. Nothing when the team of the action is unknown.
    """
    if event.acting_color is None:
        return []
    rule = ACTION_RULES[event.action]
    acting_side = colors.side_of(event.acting_color)
    views = [_view(catalog, acting_side, rule.acting, event.candidate.actor_bbox_normalized)]
    if has_mirror(event):
        other_side = colors.side_of(opposite_color(event.acting_color))
        views.append(_view(catalog, other_side, rule.mirrored, event.secondary_bbox, False))
    return [view for view in views if view is not None and view.side in sides]


def has_mirror(event: PhysicalEvent) -> bool:
    """Tell whether an action also counts for the team that did not perform it."""
    rule = ACTION_RULES[event.action]
    if rule.mirror_needs_secondary and event.secondary_bbox is None:
        return False
    return rule.mirrored is not None


def _view(
    catalog: Mapping[EventDefinitionId, EventDefinition],
    side: TeamSide,
    definition_id: EventDefinitionId | None,
    bbox: list[float] | None,
    is_acting: bool = True,
) -> TeamView | None:
    definition = catalog.get(definition_id) if definition_id is not None else None
    if definition is None:
        return None
    return TeamView(side=side, definition=definition, is_acting=is_acting, bbox=bbox)
