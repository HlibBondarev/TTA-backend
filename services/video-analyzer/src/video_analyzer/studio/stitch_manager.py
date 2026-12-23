"""Runs stitches in the background, one at a time, and persists their progress."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.studio.errors import (
    StudioError,
    StudioProjectBusyError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_models import StudioPeriodClip, StudioProject
from video_analyzer.studio.project_store import (
    REVIEW_VIDEO_FILENAME,
    ProjectChange,
    StudioProjectStore,
    mark_stitch_interrupted,
)
from video_analyzer.studio.stitcher import StitchResult, StudioStitcher, require_source_files

logger = logging.getLogger(__name__)

_COMPLETE_PERCENT = 100
# A cancelled FFmpeg process stops within a moment; the bound only covers a hanging drive.
_CANCEL_WAIT_SEC = 10.0


@dataclass(slots=True)
class _StitchJob:
    future: Future[None] = field(default_factory=Future)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    is_finished: bool = False


class StudioStitchManager:
    """Queues stitches on a single worker thread.

    The stitch state in the project file is the only source of truth, so every guard against
    concurrent changes works on the same atomic store updates as the progress itself.
    """

    def __init__(self, store: StudioProjectStore, stitcher: StudioStitcher) -> None:
        self._store = store
        self._stitcher = stitcher
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="va-studio-stitch")
        self._lock = threading.Lock()
        self._jobs: dict[UUID, _StitchJob] = {}
        self._closed = False

    def start(self, project_id: UUID) -> StudioProject:
        """Queue a stitch of the project's period clips.

        Returns:
            The project with its stitch state set to ``queued``.

        Raises:
            StudioNoClipsError: The project has no clips.
            StudioProjectBusyError: The project is already stitched, or the service is stopping.
            StudioProjectNotFoundError: The project does not exist.
            StudioSourceMissingError: A source file does not exist.
        """
        with self._lock:
            if self._closed:
                raise StudioProjectBusyError("The service is shutting down.")
            project = self._store.update(project_id, _mark_queued)
            job = _StitchJob()
            self._jobs[project_id] = job
            job.future = self._executor.submit(self._run, project_id, job)
        return project

    def cancel(self, project_id: UUID) -> None:
        """Cancel a queued or running stitch and wait until it has stopped.

        A project without an active stitch is left alone.

        Raises:
            StudioProjectNotFoundError: The project does not exist.
        """
        self._store.get(project_id)
        with self._lock:
            job = self._jobs.get(project_id)
        if job is None:
            return
        job.cancel_event.set()
        if job.future.cancel():
            self._finish(project_id, job, _mark_cancelled)
        else:
            wait([job.future], timeout=_CANCEL_WAIT_SEC)

    def shutdown(self) -> None:
        """Stop the running stitch, drop the queued ones and mark all of them as interrupted."""
        with self._lock:
            self._closed = True
            jobs = dict(self._jobs)
        for job in jobs.values():
            job.cancel_event.set()
        for project_id, job in jobs.items():
            if job.future.cancel():
                self._finish(project_id, job, mark_stitch_interrupted)
        self._executor.shutdown(wait=True)

    def _run(self, project_id: UUID, job: _StitchJob) -> None:
        # Whatever goes wrong, the project must not stay in an active state.
        outcome: ProjectChange = mark_stitch_interrupted
        try:
            result = self._stitch(project_id, job.cancel_event)
            outcome = partial(_mark_completed, result=result)
        except FFmpegCancelledError:
            if not self._closed:
                outcome = _mark_cancelled
        except (RuntimeError, OSError, ValueError) as exc:
            logger.exception("Stitch of Studio project %s failed.", project_id)
            outcome = partial(_mark_failed, message=str(exc))
        finally:
            self._finish(project_id, job, outcome)

    def _stitch(self, project_id: UUID, cancel_event: threading.Event) -> StitchResult:
        project = self._store.update(project_id, _mark_processing)
        return self._stitcher.stitch(
            project.period_clips,
            self._store.project_dir(project_id),
            on_probed=partial(self._save_probed_clips, project_id),
            on_progress=partial(self._save_progress, project_id),
            cancel_event=cancel_event,
        )

    def _save_probed_clips(self, project_id: UUID, clips: list[StudioPeriodClip]) -> None:
        # The clips cannot be patched during a stitch, so nothing newer is overwritten here.
        self._store.update(
            project_id, lambda project: project.model_copy(update={"period_clips": clips})
        )

    def _save_progress(self, project_id: UUID, stage: str, percent: int) -> None:
        try:
            self._store.update(
                project_id,
                lambda project: project.with_stitch(stage=stage, progress_percent=percent),
            )
        except StudioProjectStorageError as exc:
            # Progress is only informative; losing one update must not cost a long stitch.
            logger.warning("Stitch progress of project %s was not saved: %s", project_id, exc)

    def _finish(self, project_id: UUID, job: _StitchJob, outcome: ProjectChange) -> None:
        """Save the outcome of a job once and forget the job.

        As soon as the outcome is saved the project can be stitched again, so from then on the
        entry in ``_jobs`` may already belong to the next job.
        """
        with self._lock:
            if job.is_finished:
                return
            job.is_finished = True
        try:
            self._store.update(project_id, outcome)
        except StudioError:
            logger.exception("Stitch outcome of Studio project %s was not saved.", project_id)
        with self._lock:
            if self._jobs.get(project_id) is job:
                del self._jobs[project_id]


def _mark_queued(project: StudioProject) -> StudioProject:
    if project.stitch_state.is_active:
        raise StudioProjectBusyError("The project is already being stitched.")
    require_source_files(project.period_clips)
    return project.with_stitch(
        status="queued",
        stage="queued",
        progress_percent=0,
        error_message=None,
        started_at=datetime.now(UTC),
        completed_at=None,
    )


def _mark_processing(project: StudioProject) -> StudioProject:
    return project.with_stitch(status="processing")


def _mark_cancelled(project: StudioProject) -> StudioProject:
    return project.with_stitch(status="cancelled", stage="cancelled")


def _mark_failed(project: StudioProject, message: str) -> StudioProject:
    return project.with_stitch(status="failed", stage="failed", error_message=message)


def _mark_completed(project: StudioProject, result: StitchResult) -> StudioProject:
    return project.with_stitch(
        status="completed",
        stage="completed",
        progress_percent=_COMPLETE_PERCENT,
        completed_at=datetime.now(UTC),
        review_video_filename=REVIEW_VIDEO_FILENAME,
        review_video_probe=result.review_video_probe,
        segment_map=result.segment_map,
        is_stale=False,
    )
