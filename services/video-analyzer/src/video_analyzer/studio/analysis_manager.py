"""Analyses projects in the background and re-attributes their drafts."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import UUID

from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.analyzer import StudioAnalysisJob, StudioAnalyzer
from video_analyzer.studio.batch_session import StudioBatches, StudioBatchSession
from video_analyzer.studio.batch_state import video_identity
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import (
    StudioAnalysisUnavailableError,
    StudioError,
    StudioProjectBusyError,
    StudioProjectStorageError,
    StudioReviewNotReadyError,
)
from video_analyzer.studio.job_manager import COMPLETE_PERCENT, StudioJobKind, StudioJobManager
from video_analyzer.studio.project_models import BATCH_MODE, StudioProject
from video_analyzer.studio.project_store import (
    ProjectChange,
    analysis_inputs,
    mark_analysis_interrupted,
)
from video_analyzer.studio.reattributor import StudioReattributor

logger = logging.getLogger(__name__)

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
_NO_BATCH_JOB: dict[str, object] = {
    "batch_job_name": None,
    "batch_job_state": None,
    "batch_stage": None,
}
_NO_BATCH_TIMES: dict[str, object] = {"batch_submitted_at": None, "batch_last_polled_at": None}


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
        batches: StudioBatches,
    ) -> None:
        """Create the manager.

        Args:
            analyses: Keeps the drafts.
            analyzer: Makes the drafts.
            reattributor: Changes the drafts.
            batches: Gemini batch jobs of the analyses with ``executionMode`` "batch".
        """
        super().__init__(analyses.projects, _ANALYSIS)
        self._batches = batches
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
        self._require_available(request)
        with self._draft_of(project_id, is_waiting=False):
            return self._enqueue(
                project_id,
                self._require_analysable,
                partial(self._analyze, request),
                execution_mode=request.execution_mode,
                **_NO_BATCH_JOB,
                **_NO_BATCH_TIMES,
            )

    def resume_pending_batches(self) -> list[UUID]:
        """Go on with the analyses that waited for Gemini batch jobs when the service stopped.

        An analysis that cannot go on fails with the reason. Its jobs are kept, so a new analysis
        with the same options still finds them. If not even the reason can be saved, the next start
        of the service tries again. No project keeps the others from going on.

        Returns:
            The projects whose analysis goes on.
        """
        resumed: list[UUID] = []
        for project_id in self._store.waiting_for_batch():
            try:
                self._resume(project_id)
                resumed.append(project_id)
            except StudioError as exc:
                logger.warning("The analysis of Studio project %s ends: %s", project_id, exc)
                self._give_up(project_id, str(exc))
        return resumed

    def _give_up(self, project_id: UUID, reason: str) -> None:
        """Save why an analysis could not go on, if the project can be written at all."""
        try:
            self._store.end_analysis(project_id, partial(self._mark_failed, message=reason))
        except StudioError as exc:
            logger.warning(
                "The end of the analysis of Studio project %s was not saved; the next start of the "
                "service tries to go on with it: %s",
                project_id,
                exc,
            )

    def cancel(self, project_id: UUID) -> None:
        """Cancel the analysis of a project together with its Gemini batch jobs.

        Batch jobs that a failed analysis has left behind are cancelled as well.

        Raises:
            StudioError: See :meth:`StudioJobManager.cancel`.
        """
        super().cancel(project_id)
        # The worker has done this already, unless the analysis was still queued or had failed.
        self._batches.discard(project_id)
        if self._store.get(project_id).analysis_state.batch_job_name is not None:
            self._store.update(project_id, _without_batch_job)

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

    def _require_available(self, request: StudioAnalyzeRequest) -> None:
        reason = self._analyzer.unavailable_reason(request)
        if reason is None and request.execution_mode == BATCH_MODE:
            reason = self._batches.unavailable_reason
        if reason is not None:
            raise StudioAnalysisUnavailableError(reason)

    def _resume(self, project_id: UUID) -> None:
        state = self._store.batch_state(project_id)
        if state is None:
            raise StudioAnalysisUnavailableError("The Gemini batch jobs are not known any more.")
        self._require_available(state.request)
        self._submit(project_id, self._mark_resumed, partial(self._analyze, state.request))

    def _mark_resumed(self, project: StudioProject) -> StudioProject:
        """Queue an active analysis again; it keeps its start and its batch job."""
        self._require_analysable(project)
        self._store.require_safe_clips(project)
        return project.with_analysis(status="queued", stage="queued", progress_percent=0)

    def _require_analysable(self, project: StudioProject) -> None:
        if project.stitch_state.is_active:
            raise StudioProjectBusyError("The project is being stitched; wait or cancel that.")
        has_map = project.stitch_state.segment_map is not None
        if not has_map or self._store.review_video(project) is None:
            raise StudioReviewNotReadyError(_NO_REVIEW_VIDEO)

    def _analyze(
        self, request: StudioAnalyzeRequest, project_id: UUID, cancel_event: threading.Event
    ) -> None:
        if request.execution_mode != BATCH_MODE:
            self._batches.discard(project_id)
        try:
            self._make_draft(request, project_id, cancel_event)
        except Exception:
            # A stopping service keeps its batch jobs for the next start.
            if cancel_event.is_set() and not self._closed:
                self._batches.discard(project_id)
            raise
        self._batches.discard(project_id)

    def _make_draft(
        self, request: StudioAnalyzeRequest, project_id: UUID, cancel_event: threading.Event
    ) -> None:
        project = self._store.get(project_id)
        review_video = self._store.review_video(project)
        if review_video is None:
            raise StudioReviewNotReadyError(_NO_REVIEW_VIDEO)
        with (
            self._batch_session(request, project, review_video, cancel_event) as batches,
            self._analyses.work_dir(project_id) as work_dir,
        ):
            job = StudioAnalysisJob(
                project=project,
                request=request,
                review_video=review_video,
                work_dir=work_dir,
                cancel_event=cancel_event,
                on_progress=partial(self._save_progress, project_id),
                pass1_cache=self._analyses.pass1_cache(project_id),
                batches=batches,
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

    def _batch_session(
        self,
        request: StudioAnalyzeRequest,
        project: StudioProject,
        review_video: Path,
        cancel_event: threading.Event,
    ) -> AbstractContextManager[StudioBatchSession | None]:
        segment_map = project.stitch_state.segment_map
        if request.execution_mode != BATCH_MODE or segment_map is None:
            return nullcontext()
        return self._batches.session(
            project.project_id,
            request,
            video_identity(review_video, segment_map),
            cancel_event,
            partial(self._save_batch, project.project_id),
        )

    def _save_batch(self, project_id: UUID, **fields: object) -> None:
        """Save which batch job the analysis waits for, and what Gemini says about it."""
        try:
            self._store.update(project_id, lambda project: project.with_analysis(**fields))
        except StudioProjectStorageError as exc:
            # Only informative: the jobs themselves are remembered in a file of their own.
            logger.warning("The batch state of project %s was not saved: %s", project_id, exc)

    def _interrupted(self, project_id: UUID) -> ProjectChange:
        """Let an analysis stay active that the next start of the service can go on with."""
        try:
            if self._store.is_waiting_for_batch(project_id):
                return _unchanged
        except StudioError as exc:
            logger.warning("Studio project %s cannot be resumed: %s", project_id, exc)
        return super()._interrupted(project_id)

    def _mark_cancelled(self, project: StudioProject) -> StudioProject:
        return super()._mark_cancelled(project).with_analysis(**_NO_BATCH_JOB)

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
        **_NO_BATCH_JOB,
    )


def _without_batch_job(project: StudioProject) -> StudioProject:
    """Forget the batch job of an analysis that has ended, but not the one of a newer analysis."""
    if project.analysis_state.is_active:
        return project
    return project.with_analysis(**_NO_BATCH_JOB)


def _unchanged(project: StudioProject) -> StudioProject:
    return project
