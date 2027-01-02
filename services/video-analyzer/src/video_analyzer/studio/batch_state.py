"""What the service has to remember about its Gemini batch jobs, in ``batch_state.json`` (#291).

A batch job may need hours and is paid for even if nobody fetches its answers. The file therefore
outlives the process: the next start, or the next analysis, goes on with the same jobs.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.draft_models import StudioAnalyzeRequest
from video_analyzer.studio.project_models import StudioSegmentMap

BATCH_STATE_SCHEMA_VERSION: Literal["1.0"] = "1.0"
_KEY_DIGEST_CHARS = 16


class StudioBatchJob(CamelCaseModel):
    """One batch job of an analysis."""

    # A name of ``batch_session``, e.g. "pass1".
    stage: str
    # Digest of everything that all answers of the stage depend on.
    fingerprint: str
    batch_job_name: str = Field(min_length=1)
    model_name: str
    # Keys of the requests; once the job has ended, only of those with a usable answer.
    item_keys: list[str]
    # Videos that the job still needs.
    uploaded_file_names: list[str] = Field(default_factory=list)
    submitted_at: datetime
    has_ended: bool = False
    # Nobody wants its answers any more, but Gemini has not confirmed the cancellation yet.
    is_given_up: bool = False


class StudioBatchState(CamelCaseModel):
    """Every batch job of the analysis that has not been finished."""

    schema_version: Literal["1.0"] = BATCH_STATE_SCHEMA_VERSION
    # Options of the analysis, to go on with it after a restart.
    request: StudioAnalyzeRequest
    jobs: list[StudioBatchJob] = Field(default_factory=list)

    @property
    def is_resumable(self) -> bool:
        """Whether an analysis can go on with one of the jobs."""
        return any(not job.is_given_up for job in self.jobs)

    def with_job(self, job: StudioBatchJob) -> StudioBatchState:
        """Return a copy with a new job, or with the new state of a known one."""
        others = [item for item in self.jobs if item.batch_job_name != job.batch_job_name]
        return self.model_copy(update={"jobs": [*others, job]})

    def without_job(self, batch_job_name: str) -> StudioBatchState:
        """Return a copy without a job."""
        jobs = [item for item in self.jobs if item.batch_job_name != batch_job_name]
        return self.model_copy(update={"jobs": jobs})

    def after_clean_up(
        self, tried: Iterable[StudioBatchJob], left: Iterable[StudioBatchJob]
    ) -> StudioBatchState:
        """Return a copy without the jobs that are over; every other job stays.

        Args:
            tried: Jobs that were to be cancelled.
            left: Those of them that may still be running, with their new state.
        """
        new_states = {job.batch_job_name: job for job in left}
        over = {job.batch_job_name for job in tried} - new_states.keys()
        jobs = [
            new_states.get(job.batch_job_name, job)
            for job in self.jobs
            if job.batch_job_name not in over
        ]
        return self.model_copy(update={"jobs": jobs})


def digest_of(*parts: Any) -> str:
    """Return the SHA-256 digest of some JSON values."""
    document = json.dumps(parts, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def item_key(label: str, *parts: Any) -> str:
    """Return a key that a request also gets after a restart.

    Args:
        label: Tells a reader of the file what the request is about.
        parts: Everything that the answer depends on.
    """
    return f"{label}-{digest_of(*parts)[:_KEY_DIGEST_CHARS]}"


def unique_keys(keys: Sequence[str]) -> list[str]:
    """Number the keys that occur more than once, e.g. those of two equal events."""
    seen: dict[str, int] = {}
    unique: list[str] = []
    for key in keys:
        seen[key] = seen.get(key, 0) + 1
        unique.append(key if seen[key] == 1 else f"{key}-{seen[key]}")
    return unique


def video_identity(video: Path, segment_map: StudioSegmentMap) -> str:
    """Return a digest that tells a review video from every other one.

    Args:
        video: Review video; its size and its time of change are enough.
        segment_map: Clips that it was made of.

    Raises:
        OSError: The video cannot be read.
    """
    file = video.stat()
    return digest_of(file.st_size, file.st_mtime_ns, segment_map.model_dump(mode="json"))
