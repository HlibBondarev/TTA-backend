"""A Gemini that only exists in memory: uploads, batch jobs and no single requests (#291)."""

from __future__ import annotations

import json
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from google.genai import types

from tests.cap_ocr_support import gemini_reply
from tests.studio_analysis_support import FakeAnalysisFFmpeg, FakeVision

RUNNING, SUCCEEDED = types.JobState.JOB_STATE_RUNNING, types.JobState.JOB_STATE_SUCCEEDED
PROMPT_TOKENS, ANSWER_TOKENS = 1000, 100

Reply = dict[str, Any] | str | types.JobError | None
"""JSON of an answer, its plain text, the error of a request, or nothing at all."""


def response_of(reply: dict[str, Any] | str) -> types.GenerateContentResponse:
    """Return a real SDK response with this content and some token usage."""
    text = reply if isinstance(reply, str) else json.dumps(reply)
    return types.GenerateContentResponse.model_validate(
        {
            "candidates": [{"content": {"role": "model", "parts": [{"text": text}]}}],
            "usage_metadata": {
                "prompt_token_count": PROMPT_TOKENS,
                "candidates_token_count": ANSWER_TOKENS,
                "total_token_count": PROMPT_TOKENS + ANSWER_TOKENS,
            },
        }
    )


class FakeJob:
    """A batch job with the requests it was created with."""

    def __init__(self, name: str, model: str, requests: list[types.InlinedRequest]) -> None:
        self.name = name
        self.model = model
        self.requests = requests
        self.polls = 0

    @property
    def stage(self) -> str:
        """Kind of its first request: ``chunk``, ``row`` or ``sheet``."""
        return key_of(self.requests[0]).split("-")[0]


def key_of(request: types.InlinedRequest) -> str:
    """Return the key of a request."""
    assert request.metadata is not None
    return request.metadata["key"]


class FakeGemini:
    """Stands in for ``genai.Client``.

    ``answer`` gets every request together with the uploaded file that it watches, if there is
    one. Jobs of a stage in ``held`` keep running until the stage is taken out.
    """

    def __init__(self, answer: Callable[[types.InlinedRequest, Path | None], Reply]) -> None:
        self.answer = answer
        self.held: set[str] = set()
        self.end_state = SUCCEEDED
        self.uploads: dict[str, Path] = {}
        # What small clips contained, because their files are deleted after the upload.
        self.clips: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.jobs: dict[str, FakeJob] = {}
        self.cancelled: list[str] = []
        self.create_errors: list[Exception] = []
        self.poll_errors: list[Exception] = []
        self.cancel_errors: list[Exception] = []
        self.polled = threading.Event()
        self._lock = threading.Lock()
        self.files = SimpleNamespace(
            upload=self._upload, get=self._get_file, delete=self.deleted_file
        )
        self.batches = SimpleNamespace(create=self._create, get=self._get_job, cancel=self._cancel)
        self.models = SimpleNamespace(generate_content=self._refuse)

    @property
    def stages(self) -> list[str]:
        """Stages of all jobs in the order of their creation."""
        return [job.stage for job in self.jobs.values()]

    @property
    def open_uploads(self) -> set[str]:
        """Uploads that nobody has deleted."""
        return set(self.uploads) - set(self.deleted)

    def _upload(self, *, file: str) -> types.File:
        with self._lock:
            name = f"files/{len(self.uploads)}"
            self.uploads[name] = Path(file)
            if Path(file).is_file():
                self.clips[Path(file).name] = Path(file).read_bytes()
        return types.File(name=name, state=types.FileState.PROCESSING)

    def _get_file(self, *, name: str) -> types.File:
        return types.File(
            name=name,
            uri=f"https://example.test/{name}",
            mime_type="video/mp4",
            state=types.FileState.ACTIVE,
        )

    def deleted_file(self, *, name: str) -> None:
        """Delete an upload."""
        with self._lock:
            self.deleted.append(name)

    def _create(
        self, *, model: str, src: list[types.InlinedRequest], config: Any
    ) -> types.BatchJob:
        if self.create_errors:
            raise self.create_errors.pop(0)
        job = FakeJob(f"batches/{len(self.jobs)}", model, src)
        self.jobs[job.name] = job
        return types.BatchJob(name=job.name, state=types.JobState.JOB_STATE_PENDING)

    def _get_job(self, *, name: str) -> types.BatchJob:
        job = self.jobs[name]
        job.polls += 1
        self.polled.set()
        if self.poll_errors:
            raise self.poll_errors.pop(0)
        if job.stage in self.held:
            return types.BatchJob(name=name, state=RUNNING)
        items = [self._answer_to(request) for request in job.requests]
        return types.BatchJob(
            name=name,
            state=self.end_state,
            dest=types.BatchJobDestination(
                inlined_responses=[item for item in items if item is not None]
            ),
        )

    def _answer_to(self, request: types.InlinedRequest) -> types.InlinedResponse | None:
        contents: Any = request.contents
        file_data = getattr(contents[0], "file_data", None)
        video = self.uploads[file_data.file_uri.partition(".test/")[2]] if file_data else None
        reply = self.answer(request, video)
        if reply is None:
            return None
        if isinstance(reply, types.JobError):
            return types.InlinedResponse(metadata=request.metadata, error=reply)
        return types.InlinedResponse(metadata=request.metadata, response=response_of(reply))

    def _cancel(self, *, name: str) -> None:
        if self.cancel_errors:
            raise self.cancel_errors.pop(0)
        self.cancelled.append(name)

    @staticmethod
    def _refuse(**_: Any) -> None:
        raise AssertionError("A batch analysis must not send single requests.")


class MatchGemini(FakeGemini):
    """Answers all three stages of the analysis of one made-up match."""

    def __init__(self, vision: FakeVision, ffmpeg: FakeAnalysisFFmpeg, **caps: int | None) -> None:
        """Create the model.

        Args:
            vision: Sees the chunks.
            ffmpeg: Knows which part of the video a chunk shows.
            caps: Cap number of the acting player by color.
        """
        super().__init__(self._reply)
        self.vision = vision
        self.ffmpeg = ffmpeg
        self.caps = caps
        # When the protocol rows that Pass 1 overlooked have happened.
        self.row_time_sec = 0.0
        # Replies to use for some keys instead.
        self.scripted: Callable[[str], Reply | bool] = lambda _: False

    def _reply(self, request: types.InlinedRequest, video: Path | None) -> Reply:
        scripted = self.scripted(key_of(request))
        if not isinstance(scripted, bool):
            return scripted
        if video is None:
            return cap_reply(request, self.caps)
        if video.name.startswith("row"):
            start_sec, _ = json.loads(self.clips[video.name])
            return {
                "found": True,
                "offset_sec": self.row_time_sec - start_sec,
                "confidence": 0.9,
            }
        contents: Any = request.contents
        chunk = next(item for item in self.ffmpeg.chunks if item.path.name == video.name)
        return self.vision.analyze(chunk, contents[1]).model_dump(mode="json")


def cap_reply(request: types.InlinedRequest, caps: dict[str, int | None]) -> Reply:
    """Read the cap of the team that the prompt asks for."""
    contents: Any = request.contents
    color = next(color for color in caps if f"acting player: {color}" in contents[1])
    return gemini_reply(caps[color], 0.95, color)
