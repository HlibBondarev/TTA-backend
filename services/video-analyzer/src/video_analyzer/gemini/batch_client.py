"""Runs Gemini requests as batch jobs: for half the price, but the answers may take hours (#291).

Nothing here knows a sport or a project. A caller submits requests, remembers the job they became,
and waits for it, maybe in another process. Only public types of ``google-genai`` are used.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

from video_analyzer.config import Settings
from video_analyzer.gemini.resilience import (
    MAX_BACKOFF_SEC,
    ErrorClassification,
    GeminiErrorKind,
    classify_gemini_error,
)
from video_analyzer.logging_utils import redact_secrets

logger = logging.getLogger(__name__)

MAX_BATCH_BYTES: int = 10_000_000
"""Raw bytes of one job. Google allows 20 MB, and base64 makes images a third larger."""

ENDED_STATES: frozenset[str] = frozenset(
    {
        "JOB_STATE_SUCCEEDED",
        "JOB_STATE_PARTIALLY_SUCCEEDED",
        "JOB_STATE_FAILED",
        "JOB_STATE_CANCELLED",
        "JOB_STATE_EXPIRED",
    }
)
"""A job in any other state, also in one that is new to this service, may still get answers."""

_KEY_METADATA = "key"
_IMAGE_MIME_TYPE = "image/jpeg"
_VIDEO_MIME_TYPE = "video/mp4"
_DISPLAY_NAME = "video-analyzer"
_UNKNOWN_STATE = "JOB_STATE_UNSPECIFIED"
_ACTIVE_FILE_STATES = ("", "ACTIVE")
_FAILED_FILE_STATE = "FAILED"
_FILE_POLL_SEC = 1.5
_MAX_ATTEMPTS = 4
# A job is watched for hours, so a lost connection is normal. An error that nobody knows is not.
_MAX_UNKNOWN_ERRORS = 5
_CONCURRENCY = 8
_MILLISECONDS = 1000.0
_HTTP_NOT_FOUND = 404
# Only after these answers it is certain that Google has not created a job.
_REFUSING_STATUS_CODES = frozenset({429, 503})
_RETRYABLE_KINDS = frozenset({GeminiErrorKind.TRANSIENT, GeminiErrorKind.RATE_LIMITED})


class GeminiBatchError(RuntimeError):
    """A batch job could not be created or watched. The API key never appears in the message."""


class GeminiBatchLostError(GeminiBatchError):
    """Gemini does not know the batch job any more."""


class GeminiBatchCancelledError(RuntimeError):
    """The caller does not want the answers any more."""


@dataclass(frozen=True, slots=True)
class BatchRequest:
    """One question about a video or an image.

    Attributes:
        key: Tells the answer apart from the others of the same job.
        prompt: The question.
        config: ``GenerateContentConfig`` of the request.
        video: Video file to upload.
        fps: Rate at which the model watches the video; ``None`` keeps its default.
        image_jpeg: Image to send along with the request.
    """

    key: str
    prompt: str
    config: Any
    video: Path | None = None
    fps: float | None = None
    image_jpeg: bytes | None = None

    @property
    def size_bytes(self) -> int:
        """Size of everything that becomes a part of the job itself."""
        return len(self.prompt.encode("utf-8")) + len(self.image_jpeg or b"")


@dataclass(frozen=True, slots=True)
class SubmittedBatch:
    """Everything needed to get the answers of a job, also after a restart.

    Attributes:
        name: Name of the job at Google.
        item_keys: Keys of its requests, in their order.
        uploaded_file_names: Videos that the job needs until it has ended.
    """

    name: str
    item_keys: tuple[str, ...]
    uploaded_file_names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BatchAnswer:
    """The answer to one request; exactly one of ``response`` and ``error`` is set."""

    key: str
    response: Any = None
    error: str | None = None


def partition_requests(
    requests: Iterable[BatchRequest], max_bytes: int = MAX_BATCH_BYTES
) -> list[list[BatchRequest]]:
    """Distribute requests over as few jobs as possible, in their order.

    Args:
        requests: Requests of one stage.
        max_bytes: Most bytes of one job. Only a single request that is larger exceeds it.
    """
    parts: list[list[BatchRequest]] = []
    size = 0
    for request in requests:
        if not parts or size + request.size_bytes > max_bytes:
            parts.append([])
            size = 0
        parts[-1].append(request)
        size += request.size_bytes
    return parts


class GeminiBatchClient:
    """Creates, watches and cancels batch jobs."""

    def __init__(
        self,
        api_key: str,
        *,
        client: Any = None,
        timeout_sec: float = 180.0,
        poll_interval_sec: float = 30.0,
        retry_base_sec: float = 2.0,
    ) -> None:
        """Create the client; nothing is called yet.

        Args:
            api_key: Key of the Gemini API.
            client: ``genai.Client`` to use instead of a new one.
            timeout_sec: Longest time for one request, and for the processing of an upload.
            poll_interval_sec: Time between two looks at a job.
            retry_base_sec: First wait after an error; it doubles every time.
        """
        self._api_key = api_key.strip()
        self._secrets = (self._api_key,) if self._api_key else ()
        self._client = client
        self._client_lock = threading.Lock()
        self._timeout_sec = timeout_sec
        self._poll_interval_sec = poll_interval_sec
        self._retry_base_sec = retry_base_sec

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        """Build the client of the service."""
        return cls(
            settings.gemini_api_key,
            timeout_sec=settings.gemini_request_timeout_sec,
            poll_interval_sec=settings.studio_batch_poll_interval_sec,
            retry_base_sec=settings.gemini_retry_base_sec,
        )

    @property
    def unavailable_reason(self) -> str | None:
        """Why no job can be created with the current settings; ``None`` if it can."""
        if self._api_key or self._client is not None:
            return None
        return "GEMINI_API_KEY is not configured; batch jobs are unavailable."

    def redact(self, text: str) -> str:
        """Remove the API key from a text."""
        return redact_secrets(text, self._secrets)

    # ------------------------------------------------------------- create a job

    def submit(
        self, model_name: str, requests: Sequence[BatchRequest], cancel_event: threading.Event
    ) -> SubmittedBatch:
        """Upload the videos of some requests and create one job for all of them.

        The uploads are deleted again if there is no job in the end.

        Args:
            model_name: Model that answers the requests.
            requests: At least one request; see :func:`partition_requests`.
            cancel_event: Stops the work.

        Raises:
            GeminiBatchCancelledError: ``cancel_event`` was set.
            GeminiBatchError: An upload or the job failed.
        """
        from google.genai import types

        uploads: list[str] = []
        is_created = False
        try:
            with ThreadPoolExecutor(_CONCURRENCY, thread_name_prefix="va-batch") as pool:
                items = list(
                    pool.map(lambda item: self._item_of(item, uploads, cancel_event), requests)
                )
            job = self._attempt(
                "batches.create",
                lambda: self._genai().batches.create(
                    model=model_name,
                    src=items,
                    config=types.CreateBatchJobConfig(display_name=_DISPLAY_NAME),
                ),
                cancel_event,
                _was_refused,
            )
            is_created = True
        finally:
            if not is_created:
                self.delete_files(uploads)
        logger.info("Gemini batch job %s has %d request(s).", job.name, len(requests))
        return SubmittedBatch(
            str(job.name), tuple(request.key for request in requests), tuple(uploads)
        )

    def _item_of(
        self, request: BatchRequest, uploads: list[str], cancel_event: threading.Event
    ) -> Any:
        from google.genai import types

        contents: list[Any] = [request.prompt]
        if request.video is not None:
            contents.insert(0, self._video_part(request.video, request.fps, uploads, cancel_event))
        if request.image_jpeg is not None:
            image = types.Part.from_bytes(data=request.image_jpeg, mime_type=_IMAGE_MIME_TYPE)
            contents.insert(0, image)
        return types.InlinedRequest(
            contents=contents, config=request.config, metadata={_KEY_METADATA: request.key}
        )

    def _video_part(
        self, video: Path, fps: float | None, uploads: list[str], cancel_event: threading.Event
    ) -> Any:
        """Upload a video and wait until the model can watch it."""
        from google.genai import types

        file = self._attempt(
            "files.upload",
            lambda: self._genai().files.upload(file=str(video)),
            cancel_event,
            _is_retryable,
        )
        uploads.append(str(file.name))
        file = self._wait_until_active(file, cancel_event)
        part = types.Part.from_uri(
            file_uri=str(file.uri), mime_type=file.mime_type or _VIDEO_MIME_TYPE
        )
        if fps is not None:
            part.video_metadata = types.VideoMetadata(fps=fps)
        return part

    def _wait_until_active(self, file: Any, cancel_event: threading.Event) -> Any:
        deadline = time.monotonic() + self._timeout_sec
        name = file.name
        while (state := _name_of(file.state)) not in _ACTIVE_FILE_STATES:
            if state == _FAILED_FILE_STATE or time.monotonic() >= deadline:
                raise GeminiBatchError(f"Gemini cannot use the uploaded video {name} ({state}).")
            _pause(min(_FILE_POLL_SEC, self._poll_interval_sec), cancel_event)
            file = self._attempt(
                "files.get",
                lambda: self._genai().files.get(name=name),
                cancel_event,
                _is_retryable,
            )
        return file

    def _attempt[T](
        self,
        label: str,
        call: Callable[[], T],
        cancel_event: threading.Event,
        may_repeat: Callable[[ErrorClassification], bool],
    ) -> T:
        """Call the API, again after some errors, and never wait when nobody needs the answer."""
        attempt = 0
        while True:
            check_wanted(cancel_event)
            attempt += 1
            try:
                return call()
            except Exception as exc:
                failure, text = classify_gemini_error(exc), self._describe(exc)
            if attempt >= _MAX_ATTEMPTS or not may_repeat(failure):
                raise GeminiBatchError(f"Gemini {label} failed: {text}")
            delay_sec = failure.retry_after_sec or self._retry_base_sec * 2 ** (attempt - 1)
            logger.warning("Gemini %s failed: %s; retry in %.1fs.", label, text, delay_sec)
            _pause(min(delay_sec, MAX_BACKOFF_SEC), cancel_event)

    # ------------------------------------------------------------- wait for a job

    def wait(
        self,
        batch: SubmittedBatch,
        cancel_event: threading.Event,
        on_poll: Callable[[str], None],
    ) -> list[BatchAnswer]:
        """Wait until a job has ended, and return one answer per request.

        A job that failed or expired may still have some answers. They are paid for, so they are
        returned like those of a successful one.

        Args:
            batch: Job of :meth:`submit`.
            cancel_event: Ends the waiting at once. The job itself goes on, see :meth:`cancel`.
            on_poll: Receives the state after every look at the job.

        Raises:
            GeminiBatchCancelledError: ``cancel_event`` was set.
            GeminiBatchError: The state of the job cannot be read. It may still be running.
            GeminiBatchLostError: The job does not exist any more.
        """
        unknown_errors = 0
        while True:
            check_wanted(cancel_event)
            job, failure, text = None, None, ""
            try:
                job = self._genai().batches.get(name=batch.name)
            except Exception as exc:
                failure, text = classify_gemini_error(exc), self._describe(exc)
            if failure is not None:
                unknown_errors += failure.kind is GeminiErrorKind.UNKNOWN
                _raise_if_hopeless(batch.name, failure, unknown_errors, text)
                logger.warning("The state of %s is unknown for now: %s", batch.name, text)
            else:
                unknown_errors = 0
                state = _name_of(getattr(job, "state", None)) or _UNKNOWN_STATE
                on_poll(state)
                if state in ENDED_STATES:
                    logger.info("Gemini batch job %s has ended: %s.", batch.name, state)
                    return self._answers_of(job, state, batch.item_keys)
            _pause(self._poll_interval_sec, cancel_event)

    def _answers_of(self, job: Any, state: str, keys: Sequence[str]) -> list[BatchAnswer]:
        items = getattr(getattr(job, "dest", None), "inlined_responses", None) or []
        positions = keys if len(items) == len(keys) else [None] * len(items)
        found = {
            (item.metadata or {}).get(_KEY_METADATA, position_key): item
            for item, position_key in zip(items, positions, strict=True)
        }
        reason = self._error_text(getattr(job, "error", None))
        missing = f"The batch job ended as {state} without an answer{reason}"
        return [self._answer_of(key, found.get(key), missing) for key in keys]

    def _answer_of(self, key: str, item: Any, missing: str) -> BatchAnswer:
        if item is None:
            return BatchAnswer(key, error=missing)
        if item.response is None:
            return BatchAnswer(key, error=f"{missing}{self._error_text(item.error)}")
        return BatchAnswer(key, response=item.response)

    def _error_text(self, error: Any) -> str:
        """Return what Google says about an error, ready to be appended."""
        message = getattr(error, "message", None)
        return f": {self.redact(str(message))}" if message else ""

    # ------------------------------------------------------------- clean up

    def cancel(self, name: str) -> bool:
        """Try to cancel a job. Google only charges for what it has answered until then.

        Returns:
            Whether the job certainly does not go on: it is cancelled now, it had ended before, or
            Gemini does not know it. After any other error it may still be running.
        """
        try:
            self._genai().batches.cancel(name=name)
        except Exception as exc:
            failure, text = classify_gemini_error(exc), self._describe(exc)
        else:
            logger.info("Gemini batch job %s is cancelled.", name)
            return True
        is_over = failure.status_code == _HTTP_NOT_FOUND or (
            failure.kind is GeminiErrorKind.PERMANENT and self._has_ended(name)
        )
        if is_over:
            logger.info("Gemini batch job %s was over before it was cancelled: %s", name, text)
        else:
            logger.warning("Gemini batch job %s could not be cancelled: %s", name, text)
        return is_over

    def _has_ended(self, name: str) -> bool:
        """Look once whether a job has ended; if that does not work, nobody knows."""
        try:
            job = self._genai().batches.get(name=name)
        except Exception as exc:
            return classify_gemini_error(exc).status_code == _HTTP_NOT_FOUND
        return _name_of(getattr(job, "state", None)) in ENDED_STATES

    def delete_files(self, names: Iterable[str]) -> None:
        """Try to delete uploaded videos; Google deletes them after two days anyway."""
        with ThreadPoolExecutor(_CONCURRENCY, thread_name_prefix="va-batch") as pool:
            for name in names:
                pool.submit(self._delete_file, name)

    def _delete_file(self, name: str) -> None:
        try:
            self._genai().files.delete(name=name)
        except Exception as exc:
            logger.debug("The uploaded file %s is still there: %s", name, self._describe(exc))

    def _describe(self, error: Exception) -> str:
        return self.redact(" ".join(f"{type(error).__name__}: {error}".split()))

    def _genai(self) -> Any:
        with self._client_lock:
            if self._client is None:
                from google import genai
                from google.genai import types

                timeout_ms = max(1, round(self._timeout_sec * _MILLISECONDS))
                self._client = genai.Client(
                    api_key=self._api_key, http_options=types.HttpOptions(timeout=timeout_ms)
                )
            return self._client


def _raise_if_hopeless(
    name: str, failure: ErrorClassification, unknown_errors: int, text: str
) -> None:
    """Give up on a job that the next look will not show either."""
    if failure.status_code == _HTTP_NOT_FOUND:
        raise GeminiBatchLostError(f"Gemini does not know the batch job {name} any more: {text}")
    if failure.kind is GeminiErrorKind.PERMANENT or unknown_errors >= _MAX_UNKNOWN_ERRORS:
        raise GeminiBatchError(f"The state of the batch job {name} cannot be read: {text}")


def _is_retryable(failure: ErrorClassification) -> bool:
    return failure.kind in _RETRYABLE_KINDS


def _was_refused(failure: ErrorClassification) -> bool:
    """Tell whether a job was certainly not created; after a timeout there may be one to pay."""
    return _is_retryable(failure) and failure.status_code in _REFUSING_STATUS_CODES


def _name_of(state: Any) -> str:
    """Return the name of an enum member of the SDK, which may be missing or a plain text."""
    return str(getattr(state, "name", state) or "").upper()


def check_wanted(cancel_event: threading.Event) -> None:
    """Raise :class:`GeminiBatchCancelledError` if nobody wants the answers any more."""
    if cancel_event.is_set():
        raise GeminiBatchCancelledError("The batch job is not needed any more.")


def _pause(seconds: float, cancel_event: threading.Event) -> None:
    """Wait, but not a moment longer than the answer is needed."""
    if cancel_event.wait(seconds):
        check_wanted(cancel_event)
