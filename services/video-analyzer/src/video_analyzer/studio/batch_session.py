"""The batch jobs of one analysis: submitted once, remembered on disk and awaited (#291).

Every stage asks for its answers by key. A key that a job of an earlier attempt covers is fetched
from that job; only the other requests are submitted, and paid for, now.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from typing import Any
from uuid import UUID

from video_analyzer.gemini.batch_client import (
    BatchAnswer,
    BatchRequest,
    GeminiBatchClient,
    GeminiBatchError,
    GeminiBatchLostError,
    SubmittedBatch,
    check_wanted,
    partition_requests,
)
from video_analyzer.gemini.resilience import GeminiResilience
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.pipeline.parallel import ordered_parallel_map
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.studio.batch_state import StudioBatchJob, StudioBatchState, digest_of
from video_analyzer.studio.draft_models import StudioAnalyzeRequest
from video_analyzer.studio.errors import StudioError
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.usage import extract_usage_or_unknown

logger = logging.getLogger(__name__)

PASS1_STAGE = "pass1"
REFINER_STAGE = "protocol_refiner"
CAPS_STAGE = "pass2"
CAPS_RETRY_STAGE = "pass2_retry"

_FIRST_STATE = "JOB_STATE_PENDING"

StateChange = Callable[..., None]
"""Receives changed fields of the analysis state of the project."""


@dataclass(frozen=True, slots=True)
class BatchStage:
    """The requests of one stage have this in common.

    Attributes:
        name: Name of the stage; a stage only finds its own jobs again.
        model_name: Model that answers.
        resilience: Counts the answers against the budget of the job.
        identity: Everything else that all answers depend on, except for the video.
        build_concurrency: Number of requests that may be built at the same time.
    """

    name: str
    model_name: str
    resilience: GeminiResilience
    identity: Mapping[str, Any] = field(default_factory=dict)
    build_concurrency: int = 1


@dataclass(frozen=True, slots=True)
class StageAnswer[T]:
    """What a stage gets for one of its requests.

    Attributes:
        key: Key of the request.
        value: The parsed answer; ``None`` if there is no usable one.
        error: Why there is none.
        usage: What the answer cost; ``None`` if the model never answered.
        is_job_failure: No request of the whole job was answered.
    """

    key: str
    value: T | None = None
    error: str | None = None
    usage: GeminiTokenUsage | None = None
    is_job_failure: bool = False


class StudioBatches:
    """Starts batch sessions, and throws away what the last one of a project has left behind.

    The jobs of a project belong to its open session, if there is one. Nothing else cancels them.
    """

    def __init__(self, client: GeminiBatchClient, store: StudioProjectStore) -> None:
        """Create the service.

        Args:
            client: Talks to Gemini.
            store: Holds the state of the jobs.
        """
        self._client = client
        self._store = store
        self._lock = threading.Lock()
        # One per project. Always taken before the lock of the store, never the other way round.
        self._project_locks: dict[UUID, threading.Lock] = {}
        self._projects_in_session: set[UUID] = set()

    @property
    def unavailable_reason(self) -> str | None:
        """Why no batch job can be created; ``None`` if it can."""
        return self._client.unavailable_reason

    @contextmanager
    def session(
        self,
        project_id: UUID,
        request: StudioAnalyzeRequest,
        video: str,
        cancel_event: threading.Event,
        on_change: StateChange,
    ) -> Iterator[StudioBatchSession]:
        """Go on with the jobs that a project still has, or with none.

        The session waits until a running :meth:`discard` is done, and no other one touches its
        jobs until it is closed.

        Args:
            project_id: Analysed project.
            request: Options of the analysis.
            video: Identity of its review video.
            cancel_event: Ends every waiting.
            on_change: Receives changes of the batch fields of the analysis state.

        Raises:
            StudioProjectStorageError: The state of the jobs cannot be read or written.
        """
        with self._reserved(project_id):
            state = self._take_over(project_id, request)
            self._projects_in_session.add(project_id)
        try:
            yield StudioBatchSession(
                self._client, self._store, project_id, state, video, cancel_event, on_change
            )
        finally:
            with self._reserved(project_id):
                self._projects_in_session.discard(project_id)

    def discard(self, project_id: UUID) -> None:
        """Cancel the unfinished jobs of a project, delete their videos and forget them.

        This is only housekeeping for an analysis that has ended, so problems are logged. A job
        whose cancellation Gemini has not confirmed is remembered, and the next call or the next
        analysis tries again. If a new analysis has taken over the jobs already, nothing happens.
        """
        try:
            with self._reserved(project_id):
                if project_id in self._projects_in_session:
                    logger.info("A new analysis of Studio project %s keeps its jobs.", project_id)
                    return
                state = self._store.batch_state(project_id)
                jobs = state.jobs if state is not None else []
                self._forget(project_id, jobs, _clean_up(self._client, jobs))
        except StudioError as exc:
            logger.warning("Batch jobs of Studio project %s are left: %s", project_id, exc)

    @contextmanager
    def _reserved(self, project_id: UUID) -> Iterator[None]:
        """Keep the jobs of a project from being taken over and cancelled at the same time."""
        with self._lock:
            lock = self._project_locks.setdefault(project_id, threading.Lock())
        with lock:
            yield

    def _take_over(self, project_id: UUID, request: StudioAnalyzeRequest) -> StudioBatchState:
        """Return the jobs of a project for an analysis with other options, maybe.

        The new options are saved at once. If all answers come from known jobs, nothing else would
        save them, and the analysis would go on with the old options after a restart.
        """
        stored = self._store.batch_state(project_id)
        state = StudioBatchState(request=request, jobs=stored.jobs if stored is not None else [])
        if stored is not None and stored.jobs and stored.request != request:
            self._store.save_batch_state(project_id, state)
        return state

    def _forget(
        self, project_id: UUID, tried: Sequence[StudioBatchJob], left: Sequence[StudioBatchJob]
    ) -> None:
        """Remove the jobs that are over, but none that somebody has added in the meantime."""
        if left:
            logger.warning(
                "%d batch job(s) of Studio project %s may still be running; the next cancellation "
                "or analysis tries again.",
                len(left),
                project_id,
            )
        with self._store.locked():
            current = self._store.batch_state(project_id)
            remaining = current.after_clean_up(tried, left) if current is not None else None
            if remaining is not None and remaining.jobs:
                self._store.save_batch_state(project_id, remaining)
            else:
                self._store.drop_batch_state(project_id)


class StudioBatchSession:
    """Runs the batch jobs of one analysis, stage by stage."""

    def __init__(
        self,
        client: GeminiBatchClient,
        store: StudioProjectStore,
        project_id: UUID,
        state: StudioBatchState,
        video: str,
        cancel_event: threading.Event,
        on_change: StateChange,
    ) -> None:
        self._client = client
        self._store = store
        self._project_id = project_id
        self._state = state
        self._video = video
        self._cancel_event = cancel_event
        self._on_change = on_change

    def run[T](
        self,
        stage: BatchStage,
        keys: Sequence[str],
        build: Callable[[str], BatchRequest],
        parse: Callable[[str, Any], T],
    ) -> Iterator[StageAnswer[T]]:
        """Yield one answer per key, as soon as its job has ended.

        Whatever goes wrong with a job or a request becomes the error of an answer. So the others
        are not lost, and nothing is asked again at the price of a single request.

        Args:
            stage: What the requests have in common.
            keys: A unique key for every wanted answer; the same one after a restart.
            build: Returns the request of a key. It is only called if the request is needed.
            parse: Reads the answer to a key, and raises any error if it is not usable.

        Raises:
            FFmpegCancelledError: The analysis was cancelled while a clip was cut.
            GeminiBatchCancelledError: The analysis was cancelled.
            GeminiCallBlockedError: The budget of the analysis is used up.
            StudioProjectStorageError: The state of the jobs cannot be saved.
        """
        fingerprint = digest_of(self._video, stage.name, stage.model_name, dict(stage.identity))
        wanted = set(keys)
        jobs = self._adopt(stage, fingerprint, wanted)
        known = {key for job in jobs for key in job.item_keys}
        built = self._build_all(stage, [key for key in keys if key not in known], build)
        yield from (item for item in built if isinstance(item, StageAnswer))
        for part in partition_requests(item for item in built if isinstance(item, BatchRequest)):
            try:
                jobs.append(self._submit(stage, fingerprint, part))
            except GeminiBatchError as exc:
                logger.warning("The %s batch was not submitted: %s", stage.name, exc)
                for request in part:
                    yield StageAnswer(request.key, error=str(exc), is_job_failure=True)
        for job in jobs:
            yield from self._collect(stage, job, wanted, parse)

    # ------------------------------------------------------------- jobs of the past

    def _adopt(self, stage: BatchStage, fingerprint: str, wanted: set[str]) -> list[StudioBatchJob]:
        """Return the known jobs that answer some of the wanted keys, and give up the others."""
        adopted: list[StudioBatchJob] = []
        useless: list[StudioBatchJob] = []
        for job in self._state.jobs:
            if job.stage == stage.name:
                is_same_work = job.fingerprint == fingerprint and not job.is_given_up
                is_useful = is_same_work and not wanted.isdisjoint(job.item_keys)
                (adopted if is_useful else useless).append(job)
        if useless:
            left = _clean_up(self._client, useless)
            self._save(self._state.after_clean_up(useless, left))
        for job in adopted:
            logger.info("The %s stage goes on with %s.", stage.name, job.batch_job_name)
        return adopted

    # ------------------------------------------------------------- new jobs

    def _build_all(
        self, stage: BatchStage, keys: Sequence[str], build: Callable[[str], BatchRequest]
    ) -> list[BatchRequest | StageAnswer]:
        """Return the request of every key, or the reason why there is none."""
        if keys:
            stage.resilience.require_budget(len(keys))

        def request_of(key: str) -> BatchRequest | StageAnswer:
            try:
                return build(key)
            except FFmpegCancelledError:
                raise
            except Exception as exc:  # The video around one request may be damaged.
                return StageAnswer(key, error=self._client.redact(str(exc)))

        return ordered_parallel_map(
            request_of,
            keys,
            stage.build_concurrency,
            before_task=lambda: check_wanted(self._cancel_event),
        )

    def _submit(
        self, stage: BatchStage, fingerprint: str, requests: Sequence[BatchRequest]
    ) -> StudioBatchJob:
        batch = self._client.submit(stage.model_name, requests, self._cancel_event)
        job = StudioBatchJob(
            stage=stage.name,
            fingerprint=fingerprint,
            batch_job_name=batch.name,
            model_name=stage.model_name,
            item_keys=list(batch.item_keys),
            uploaded_file_names=list(batch.uploaded_file_names),
            submitted_at=datetime.now(UTC),
        )
        try:
            self._save(self._state.with_job(job))
        except StudioError:  # Nobody could find the job again, but it would have to be paid.
            if _clean_up(self._client, [job]):
                logger.exception(
                    "Gemini batch job %s of Studio project %s is still running remotely, but it "
                    "could neither be remembered nor cancelled. Cancel it at Google.",
                    job.batch_job_name,
                    self._project_id,
                )
            raise
        self._note_state(job, _FIRST_STATE)
        return job

    # ------------------------------------------------------------- answers

    def _collect[T](
        self,
        stage: BatchStage,
        job: StudioBatchJob,
        wanted: Collection[str],
        parse: Callable[[str, Any], T],
    ) -> list[StageAnswer[T]]:
        """Wait for a job and read its answers to the wanted keys."""
        keys = [key for key in job.item_keys if key in wanted]
        batch = SubmittedBatch(job.batch_job_name, tuple(keys))
        try:
            raw = self._client.wait(batch, self._cancel_event, partial(self._note_state, job))
        except GeminiBatchError as exc:
            if isinstance(exc, GeminiBatchLostError):
                self._end(job, job.item_keys)
            logger.warning("The %s batch has no answers: %s", stage.name, exc)
            return [StageAnswer(key, error=str(exc), is_job_failure=True) for key in keys]
        has_answers = any(answer.response is not None for answer in raw)
        answers = [self._read(stage, answer, parse, has_answers) for answer in raw]
        self._end(job, [answer.key for answer in answers if answer.value is None])
        return answers

    def _read[T](
        self,
        stage: BatchStage,
        answer: BatchAnswer,
        parse: Callable[[str, Any], T],
        has_answers: bool,
    ) -> StageAnswer[T]:
        if answer.response is None:
            return StageAnswer(answer.key, error=answer.error, is_job_failure=not has_answers)
        usage = extract_usage_or_unknown(answer.response).model_copy(
            update={"is_batch": True, "model_name": stage.model_name}
        )
        stage.resilience.record_batch_answer(usage)
        try:
            return StageAnswer(answer.key, value=parse(answer.key, answer.response), usage=usage)
        except Exception as exc:  # Every parser has its own errors.
            return StageAnswer(answer.key, error=self._client.redact(str(exc)), usage=usage)

    def _end(self, job: StudioBatchJob, useless_keys: Collection[str]) -> None:
        """Delete the videos of a job that has ended, and forget its useless answers.

        The next attempt therefore asks for them again instead of finding them useless again.
        """
        self._client.delete_files(job.uploaded_file_names)
        usable_keys = [key for key in job.item_keys if key not in useless_keys]
        if not usable_keys:
            self._save(self._state.without_job(job.batch_job_name))
            return
        ended = {"item_keys": usable_keys, "uploaded_file_names": [], "has_ended": True}
        self._save(self._state.with_job(job.model_copy(update=ended)))

    # ------------------------------------------------------------- state

    def _save(self, state: StudioBatchState) -> None:
        self._store.save_batch_state(self._project_id, state)
        self._state = state

    def _note_state(self, job: StudioBatchJob, state: str) -> None:
        self._on_change(
            batch_job_name=job.batch_job_name,
            batch_job_state=state,
            batch_stage=job.stage,
            batch_submitted_at=job.submitted_at,
            batch_last_polled_at=datetime.now(UTC),
        )


def _clean_up(client: GeminiBatchClient, jobs: Sequence[StudioBatchJob]) -> list[StudioBatchJob]:
    """Cancel jobs that nobody waits for any more, and delete the videos of those that are over.

    Returns:
        The jobs that may still be running, marked as given up. They still need their videos.
    """
    over: list[StudioBatchJob] = []
    left: list[StudioBatchJob] = []
    for job in jobs:
        if job.has_ended or client.cancel(job.batch_job_name):
            over.append(job)
        else:
            left.append(job.model_copy(update={"is_given_up": True}))
    client.delete_files([name for job in over for name in job.uploaded_file_names])
    return left
