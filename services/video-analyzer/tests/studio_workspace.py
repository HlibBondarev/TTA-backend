"""A Match Studio workspace on disk in which FFmpeg and all models are fakes (#279)."""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import UUID

from tests.studio_analysis_support import (
    OTHER_BOX,
    FakeAnalysisFFmpeg,
    FakeCapResolver,
    FakeDetector,
    FakeVision,
    app_settings,
    open_play_vision,
    period_map,
    seen,
)
from tests.studio_support import create_request, video_probe
from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector
from video_analyzer.gemini.batch_client import GeminiBatchClient
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass2.cap_resolver import BaseCapResolver
from video_analyzer.studio.analysis_manager import StudioAnalysisManager
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.analyzer import StudioAnalyzer
from video_analyzer.studio.batch_session import StudioBatches
from video_analyzer.studio.crop_rescan import CropSheetRescan
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioAnalyzeRequest
from video_analyzer.studio.dual_vision import BaseDualPass1Analyzer, PhysicalChunkResult
from video_analyzer.studio.job_manager import StudioJobManager
from video_analyzer.studio.pass1_dual import DualPass1
from video_analyzer.studio.pass2_dual import DualPass2
from video_analyzer.studio.project_files import REVIEW_VIDEO_FILENAME
from video_analyzer.studio.project_models import StudioProject, StudioSegmentMap
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.protocol_refiner import ProtocolRefiner
from video_analyzer.studio.reattributor import StudioReattributor
from video_analyzer.studio.reentry_detector import StudioReentryDetector
from video_analyzer.studio.services import StudioServices, build_studio_services
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher

# Only an analysis that hangs takes this long; a real one can need over 20 s on a busy laptop.
_WAIT_TIMEOUT_SEC = 60.0
_WAIT_POLL_SEC = 0.005


def two_steals() -> FakeVision:
    """Return a vision model that sees a steal of each team in one period of 600 s."""
    return open_play_vision(
        seen(100.0, "STEAL"), seen(130.0, "STEAL", "blue", actor_bbox_normalized=OTHER_BOX)
    )


class FakeStudio:
    """Stores stitched projects and analyses them without video, models or a network.

    By default the video shows a steal of each team in one period of 600 s: at 100 s by the home
    player with cap 7, at 130 s by the guest player with cap 5.
    """

    def __init__(
        self,
        root: Path,
        vision: BaseDualPass1Analyzer | None = None,
        resolver: BaseCapResolver | None = None,
        ffmpeg: Any = None,
        batch_client: GeminiBatchClient | None = None,
        refiner: ProtocolRefiner | None = None,
        detector: BaseObjectDetector | None = None,
        fallback: BaseCapResolver | None = None,
        **settings: Any,
    ) -> None:
        self.settings: Settings = app_settings(studio_projects_dir=str(root), **settings)
        self.vision: Any = vision or two_steals()
        self.resolver: Any = resolver or FakeCapResolver(white=7, blue=5)
        self.fallback = fallback
        self.detector = detector or FakeDetector()
        self.ffmpeg = ffmpeg or FakeAnalysisFFmpeg()
        # Without a key it cannot reach Gemini.
        self.batch_client = batch_client or GeminiBatchClient("")
        self.refiner = refiner
        self.store = StudioProjectStore(root)
        self.analyses = StudioAnalysisStore(self.store)
        self.manager = self.build_manager(self.analyses)

    def build_manager(self, analyses: StudioAnalysisStore) -> StudioAnalysisManager:
        """Wire the real manager, analyzer and reattributor with the fakes."""
        ffmpeg: Any = self.ffmpeg
        analyzer = StudioAnalyzer(
            self.settings,
            ffmpeg,
            DualPass1(ffmpeg, self.vision),
            DualPass2(
                self.settings,
                ffmpeg,
                lambda _: self.detector,
                lambda _: (self.resolver, self.fallback),
            ),
            self.refiner,
        )
        rescan = CropSheetRescan(self.settings, analyses, lambda _: self.resolver)
        reattributor = StudioReattributor(self.settings, analyses, rescan)
        return StudioAnalysisManager(
            analyses, analyzer, reattributor, StudioBatches(self.batch_client, analyses.projects)
        )

    def services(self) -> StudioServices:
        """Return the workspace for an application that uses this studio."""
        ffmpeg: Any = self.ffmpeg
        return replace(
            build_studio_services(self.settings, ffmpeg),
            store=self.store,
            stitch_manager=StudioStitchManager(self.store, StudioStitcher(ffmpeg)),
            analyses=self.analyses,
            analysis_manager=self.manager,
            reentry_detector=StudioReentryDetector(self.analyses, ffmpeg),
        )

    def add_project(self, segment_map: StudioSegmentMap | None = None, **values: Any) -> UUID:
        """Store a project with a review video and return its id."""
        project_id = self.store.create(create_request(**values)).project_id
        timeline = segment_map or period_map((1, 600.0), folder="X:/missing")
        (self.store.project_dir(project_id) / REVIEW_VIDEO_FILENAME).write_bytes(b"review")
        project = self.store.update(
            project_id,
            lambda project: project.with_stitch(
                status="completed",
                segment_map=timeline,
                review_video_filename=REVIEW_VIDEO_FILENAME,
            ),
        )
        self.show_review(project)
        return project_id

    def show_review(self, project: StudioProject) -> None:
        """Let the fake FFmpeg know the review video of a project."""
        segment_map = project.stitch_state.segment_map
        assert segment_map is not None
        self.ffmpeg.probes[REVIEW_VIDEO_FILENAME] = video_probe(
            duration_sec=segment_map.total_duration_sec, width=960, height=540, fps=30.0
        )

    def analyze(self, project_id: UUID, **options: Any) -> StudioAnalysisDraft:
        """Analyze a project, wait for the end and return the draft."""
        self.manager.start(project_id, StudioAnalyzeRequest(**options))
        project = self.wait(project_id)
        assert project.analysis_state.status == "completed", project.analysis_state
        return self.analyses.draft(project_id)

    def wait(self, project_id: UUID) -> StudioProject:
        """Wait until no analysis of the project is running."""
        return wait_for_job(self.store, self.manager, project_id)


class VisionGate:
    """Holds the vision model until it is opened, like a slow answer of Gemini."""

    def __init__(self, studio: FakeStudio) -> None:
        self.reached = threading.Event()
        self.opened = threading.Event()
        self._ffmpeg = studio.ffmpeg
        self._answer = studio.vision.analyze
        studio.vision.analyze = self._analyze

    def open_when_cancelled(self) -> None:
        """Open the gate as soon as the held analysis is told to stop, and never earlier."""
        cancel_event: threading.Event = self._ffmpeg.cancel_event

        def open_afterwards() -> None:
            if cancel_event.wait(_WAIT_TIMEOUT_SEC):
                self.opened.set()

        threading.Thread(target=open_afterwards, daemon=True).start()

    def wait_until_reached(self) -> None:
        """Wait until the worker is inside the analysis."""
        assert self.reached.wait(_WAIT_TIMEOUT_SEC), "The analysis did not start."

    def _analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        self.reached.set()
        assert self.opened.wait(_WAIT_TIMEOUT_SEC), "The gate was never opened."
        return self._answer(chunk, prompt)


def wait_for_job(
    store: StudioProjectStore, manager: StudioJobManager, project_id: UUID
) -> StudioProject:
    """Wait until the worker is done with a job and return the project."""
    deadline = time.monotonic() + _WAIT_TIMEOUT_SEC
    while manager.is_running(project_id) or manager.state_of(store.get(project_id)).is_active:
        assert time.monotonic() < deadline, f"The job of {project_id} did not end."
        time.sleep(_WAIT_POLL_SEC)
    return store.get(project_id)
