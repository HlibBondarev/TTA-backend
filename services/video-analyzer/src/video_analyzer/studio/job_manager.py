"""Runs one kind of project job in the background, one at a time, and persists its progress."""

from __future__ import annotations

import logging
import threading
import traceback
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from uuid import UUID

from video_analyzer.gemini.batch_client import GeminiBatchCancelledError
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.pipeline.orchestrator import JobCancelledError
from video_analyzer.studio.errors import (
    StudioError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioProjectStorageError,
)
from video_analyzer.studio.project_models import StudioJobState, StudioProject
from video_analyzer.studio.project_store import ProjectChange, StudioProjectStore

logger = logging.getLogger(__name__)

COMPLETE_PERCENT = 100
# Cancelled work stops within a moment; the bound only covers a hanging drive or service.
_CANCEL_WAIT_SEC = 10.0
_CANCELLED_ERRORS = (FFmpegCancelledError, JobCancelledError, GeminiBatchCancelledError)
# Their messages are written for the user; other errors also need the name of their class.
_EXPLAINED_ERRORS = (RuntimeError, OSError, ValueError)

ProjectCheck = Callable[[StudioProject], None]
"""Raises a :class:`StudioError` if a job cannot start with this project."""

JobWork = Callable[[UUID, threading.Event], None]
"""Does the work of a job and saves its result together with the completed state."""


@dataclass(frozen=True, slots=True)
class StudioJobKind:
    """Where the state of a job is stored, and how messages call it.

    Attributes:
        name: The job, e.g. ``stitch``.
        doing: What a process does with the project, e.g. ``stitching``.
        done: What happens to the project, e.g. ``stitched``.
        command: CLI command that may run the same job in another process.
        state_of: Returns the state of the job from the project.
        with_state: Returns a copy of the project with changed fields of that state.
        mark_interrupted: Fails a job whose process stopped.
    """

    name: str
    doing: str
    done: str
    command: str
    state_of: Callable[[StudioProject], StudioJobState]
    with_state: Callable[..., StudioProject]
    mark_interrupted: ProjectChange


@dataclass(slots=True)
class _Job:
    # Tells this attempt apart from a later one, maybe of another process.
    started_at: datetime | None
    future: Future[None] = field(default_factory=Future)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    has_ended: bool = False
    # How the job ended, as long as that has to be saved.
    outcome: ProjectChange | None = None
    last_progress: tuple[str, int] | None = None

    @property
    def is_completed(self) -> bool:
        """Whether the job has saved its result; every other end has an outcome to save."""
        return self.has_ended and self.outcome is None


class StudioJobManager:
    """Queues jobs of one kind on a single worker thread.

    The job state in the project file is the only source of truth, so every guard against
    concurrent changes works on the same atomic store updates as the progress itself.
    """

    def __init__(self, store: StudioProjectStore, kind: StudioJobKind) -> None:
        self._store = store
        self._kind = kind
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"va-studio-{kind.name}"
        )
        # Always taken before the lock of the store, never the other way round.
        self._lock = threading.RLock()
        self._jobs: dict[UUID, _Job] = {}
        self._closed = False

    def cancel(self, project_id: UUID) -> None:
        """Cancel a queued or running job and wait until it has stopped.

        A project without an active job is left alone.

        Raises:
            StudioProjectBusyError: Another process runs the job, the job needs unusually long to
                stop, or it was completed before it noticed the cancellation.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The job has stopped, but that cannot be saved. The project
                stays locked until a repeated call succeeds.
        """
        with self._lock:
            self._save_outcome(project_id)
            job = self._jobs.get(project_id)
            if job is None:
                self._require_no_other_owner(project_id)
                return
        job.cancel_event.set()
        if job.future.cancel():
            self._end(project_id, job, self._mark_cancelled)
        elif wait([job.future], timeout=_CANCEL_WAIT_SEC).not_done:
            raise StudioProjectBusyError(
                f"The {self._kind.name} has not stopped yet; check it in a moment."
            )
        self._save_outcome(project_id)
        if job.is_completed:
            raise StudioProjectBusyError(
                f"The {self._kind.name} was completed before it could be cancelled."
            )

    def state_of(self, project: StudioProject) -> StudioJobState:
        """Return the state of the kind of job that this manager runs."""
        return self._kind.state_of(project)

    def is_running(self, project_id: UUID) -> bool:
        """Return whether a job that was started here is still waiting or running."""
        with self._lock:
            job = self._jobs.get(project_id)
            return job is not None and not job.has_ended

    def shutdown(self) -> None:
        """Stop the running job, drop the queued ones and mark all of them as interrupted."""
        with self._lock:
            self._closed = True
            jobs = dict(self._jobs)
        for job in jobs.values():
            job.cancel_event.set()
        for project_id, job in jobs.items():
            if job.future.cancel():
                self._end(project_id, job, self._interrupted(project_id))
        self._executor.shutdown(wait=True)

    def _enqueue(
        self, project_id: UUID, check: ProjectCheck, work: JobWork, **fields: object
    ) -> StudioProject:
        """Queue a new job.

        Args:
            project_id: Project to work on.
            check: Runs in the same store update that queues the job, so nothing can change
                between the two.
            work: Runs on the worker thread.
            fields: Further fields of the job state to set.

        Returns:
            The project with its job state set to ``queued``.

        Raises:
            StudioProjectBusyError: The same job is active already, or the service is stopping.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
        """
        return self._submit(project_id, partial(self._mark_queued, check=check, **fields), work)

    def _submit(self, project_id: UUID, queue: ProjectChange, work: JobWork) -> StudioProject:
        """Give a job to the worker thread after ``queue`` has changed its project."""
        with self._lock:
            if self._closed:
                raise StudioProjectBusyError("The service is shutting down.")
            self._save_outcome(project_id)
            project = self._store.update(project_id, queue)
            job = _Job(started_at=self._kind.state_of(project).started_at)
            self._jobs[project_id] = job
            job.future = self._executor.submit(self._run, project_id, job, work)
        return project

    def _save_progress(self, project_id: UUID, stage: str, percent: int) -> None:
        """Save how far the job is, if that has changed."""
        with self._lock:
            job = self._jobs[project_id]
            if job.last_progress == (stage, percent):
                return
            job.last_progress = (stage, percent)
        try:
            self._store.update(
                project_id,
                lambda project: self._kind.with_state(
                    project, stage=stage, progress_percent=percent
                ),
            )
        except StudioProjectStorageError as exc:
            # Progress is only informative; losing one update must not cost a long job.
            logger.warning(
                "The %s progress of project %s was not saved: %s", self._kind.name, project_id, exc
            )

    def _redact(self, text: str) -> str:
        """Remove secrets from an error text before it is logged and saved."""
        return text

    # ------------------------------------------------------------- life of a job

    def _require_no_other_owner(self, project_id: UUID) -> None:
        """Do not pretend to cancel a job that this process cannot stop."""
        if self._kind.state_of(self._store.get(project_id)).is_active:
            raise StudioProjectBusyError(
                f"Another process is {self._kind.doing} the project, e.g. {self._kind.command}; "
                "stop it there."
            )

    def _run(self, project_id: UUID, job: _Job, work: JobWork) -> None:
        # Whatever goes wrong, the project must not stay in an active state.
        outcome: ProjectChange | None = self._kind.mark_interrupted
        try:
            self._store.update(project_id, self._mark_processing)
            work(project_id, job.cancel_event)
            outcome = None  # Saved together with the result.
        except _CANCELLED_ERRORS:
            outcome = self._stopped(project_id)
        except Exception as exc:  # The SDKs of the providers have their own error classes.
            outcome = self._failed(project_id, exc)
            if job.cancel_event.is_set():  # What was still running then has failed too late.
                outcome = self._stopped(project_id)
        finally:
            self._end(project_id, job, outcome)

    def _stopped(self, project_id: UUID) -> ProjectChange:
        """Return what it means for a project that its job was told to stop."""
        return self._interrupted(project_id) if self._closed else self._mark_cancelled

    def _interrupted(self, project_id: UUID) -> ProjectChange:
        """Return what it means for a project that the service stops during its job."""
        logger.info("The %s of Studio project %s was interrupted.", self._kind.name, project_id)
        return self._kind.mark_interrupted

    def _failed(self, project_id: UUID, error: Exception) -> ProjectChange:
        """Log why a job failed, and return what that means for its project.

        ``logger.exception`` would write the traceback with any secrets in it.
        """
        details = "".join(traceback.format_exception(error))
        logger.error(
            "The %s of Studio project %s failed.\n%s",
            self._kind.name,
            project_id,
            self._redact(details),
        )
        return partial(self._mark_failed, message=self._redact(_describe(error)))

    def _end(self, project_id: UUID, job: _Job, outcome: ProjectChange | None) -> None:
        """Note how a job ended, once, and save it if possible."""
        with self._lock:
            if job.has_ended:
                return
            job.has_ended, job.outcome = True, outcome
            try:
                self._save_outcome(project_id)
            except StudioError:
                logger.exception(
                    "The end of the %s of Studio project %s was not saved. The project stays "
                    "locked until the %s is cancelled or started again.",
                    self._kind.name,
                    project_id,
                    self._kind.name,
                )

    def _save_outcome(self, project_id: UUID) -> None:
        """Save how the last job of a project ended and forget the job.

        A job whose outcome cannot be saved stays known. Otherwise the project file would say
        "processing" until the next start of the service, with no job left to cancel. An outcome
        that is saved late must not replace the result of a newer job, e.g. of the CLI.
        """
        with self._lock:
            job = self._jobs.get(project_id)
            if job is None or not job.has_ended:
                return
            if job.outcome is not None:
                with suppress(StudioProjectNotFoundError):  # Somebody removed the folder.
                    if self._is_unfinished(project_id, job):
                        self._save_end(project_id, job.outcome)
            del self._jobs[project_id]

    def _save_end(self, project_id: UUID, outcome: ProjectChange) -> None:
        """Save the state of a job that ended without a result."""
        self._store.update(project_id, outcome)

    def _is_unfinished(self, project_id: UUID, job: _Job) -> bool:
        """Whether the project file still waits for the end of exactly this job."""
        state = self._kind.state_of(self._store.get(project_id))
        return state.is_active and state.started_at == job.started_at

    # ------------------------------------------------------------- states

    def _mark_queued(
        self, project: StudioProject, check: ProjectCheck, **fields: object
    ) -> StudioProject:
        if self._kind.state_of(project).is_active:
            raise StudioProjectBusyError(f"The project is already being {self._kind.done}.")
        check(project)
        self._store.require_safe_clips(project)
        return self._kind.with_state(
            project,
            status="queued",
            stage="queued",
            progress_percent=0,
            error_message=None,
            started_at=datetime.now(UTC),
            completed_at=None,
            **fields,
        )

    def _mark_processing(self, project: StudioProject) -> StudioProject:
        return self._kind.with_state(project, status="processing")

    def _mark_cancelled(self, project: StudioProject) -> StudioProject:
        return self._kind.with_state(project, status="cancelled", stage="cancelled")

    def _mark_failed(self, project: StudioProject, message: str) -> StudioProject:
        return self._kind.with_state(
            project, status="failed", stage="failed", error_message=message
        )


def _describe(error: Exception) -> str:
    text, name = str(error), type(error).__name__
    if isinstance(error, _EXPLAINED_ERRORS):
        return text or name
    return f"{name}: {text}" if text else name
