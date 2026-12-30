"""Analyses projects in the background and re-attributes their drafts."""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.analyzer import StudioAnalysisJob, StudioAnalyzer
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import (
    StudioAnalysisUnavailableError,
    StudioProjectBusyError,
    StudioReviewNotReadyError,
)
from video_analyzer.studio.job_manager import COMPLETE_PERCENT, StudioJobKind, StudioJobManager
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.project_store import (
    ProjectChange,
    analysis_inputs,
    mark_analysis_interrupted,
)
from video_analyzer.studio.reattributor import StudioReattributor

_ANALYSIS = StudioJobKind(
    name="analysis",
    doing="analysing",
    done="analysed",
    command="studio-analyze",
    state_of=lambda project: project.analysis_state,
    with_state=StudioProject.with_analysis,
    mark_interrupted=mark_analysis_interrupted,
)
_NO_REVIEW_VIDEO = "The project has no review video yet; stitch its clips first."


class StudioAnalysisManager(StudioJobManager):
    """Queues analyses on a single worker thread, and keeps re-attributions out of their way.

    A project is never analysed while it is stitched or re-attributed, and never re-attributed
    while it is analysed.
    """

    def __init__(
        self,
        analyses: StudioAnalysisStore,
        analyzer: StudioAnalyzer,
        reattributor: StudioReattributor,
    ) -> None:
        super().__init__(analyses.projects, _ANALYSIS)
        self._analyses = analyses
        self._analyzer = analyzer
        self._reattributor = reattributor
        self._draft_locks: dict[UUID, threading.Lock] = {}

    def start(self, project_id: UUID, request: StudioAnalyzeRequest) -> StudioProject:
        """Queue an analysis of the project's review video.

        Args:
            project_id: Stitched project.
            request: Options of the analysis.

        Returns:
            The project with its analysis state set to ``queued``.

        Raises:
            StudioAnalysisUnavailableError: The service lacks the settings for an analysis.
            StudioProjectBusyError: The project is stitched, analysed or re-attributed right now,
                the service is stopping, or a source clip lies in a temp folder of the service.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
            StudioReviewNotReadyError: The project has no review video.
        """
        reason = self._analyzer.unavailable_reason(request)
        if reason is not None:
            raise StudioAnalysisUnavailableError(reason)
        with self._draft_of(project_id, is_waiting=False):
            return self._enqueue(
                project_id, self._require_analysable, partial(self._analyze, request)
            )

    def reattribute(
        self, project_id: UUID, request: StudioReattributeRequest
    ) -> StudioAnalysisDraft:
        """Attribute the events of the draft again, see :meth:`StudioReattributor.reattribute`.

        Several re-attributions of one project run one after the other.

        Raises:
            StudioError: See :meth:`StudioReattributor.reattribute`.
            pydantic.ValidationError: The changes do not fit the project.
        """
        with self._draft_of(project_id, is_waiting=True):
            return self._reattributor.reattribute(project_id, request)

    @contextmanager
    def _draft_of(self, project_id: UUID, *, is_waiting: bool) -> Iterator[None]:
        """Reserve the draft of a project, if necessary after its current re-attribution."""
        with self._lock:
            lock = self._draft_locks.setdefault(project_id, threading.Lock())
        if not lock.acquire(blocking=is_waiting):
            raise StudioProjectBusyError(
                "The draft of the project is being re-attributed; try again in a moment."
            )
        try:
            yield
        finally:
            lock.release()

    def _require_analysable(self, project: StudioProject) -> None:
        if project.stitch_state.is_active:
            raise StudioProjectBusyError("The project is being stitched; wait or cancel that.")
        has_map = project.stitch_state.segment_map is not None
        if not has_map or self._store.review_video(project) is None:
            raise StudioReviewNotReadyError(_NO_REVIEW_VIDEO)

    def _analyze(
        self, request: StudioAnalyzeRequest, project_id: UUID, cancel_event: threading.Event
    ) -> None:
        project = self._store.get(project_id)
        review_video = self._store.review_video(project)
        if review_video is None:
            raise StudioReviewNotReadyError(_NO_REVIEW_VIDEO)
        with self._analyses.work_dir(project_id) as work_dir:
            job = StudioAnalysisJob(
                project=project,
                request=request,
                review_video=review_video,
                work_dir=work_dir,
                cancel_event=cancel_event,
                on_progress=partial(self._save_progress, project_id),
                pass1_cache=self._analyses.pass1_cache(project_id),
            )
            findings = self._analyzer.analyze(job)
            # A change of the players has to wait until the draft that needs them is saved.
            with self._store.locked():
                result = self._analyzer.attribute(job, findings, self._store.get(project_id))
                self._analyses.publish(
                    result.draft,
                    result.evidence,
                    job.crop_sheets,
                    partial(_mark_completed, analysed=project),
                    cancel_event,
                )

    def _save_end(self, project_id: UUID, outcome: ProjectChange) -> None:
        self._store.end_analysis(project_id, outcome)

    def _redact(self, text: str) -> str:
        return self._analyzer.redact(text)


def _mark_completed(project: StudioProject, analysed: StudioProject) -> StudioProject:
    return project.with_analysis(
        status="completed",
        stage="completed",
        progress_percent=COMPLETE_PERCENT,
        completed_at=datetime.now(UTC),
        has_draft=True,
        is_stale=analysis_inputs(project) != analysis_inputs(analysed),
    )
