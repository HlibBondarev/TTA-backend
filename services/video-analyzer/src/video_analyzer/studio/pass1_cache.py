"""Keeps the Pass 1 answers of an analysis until its draft is saved (#285).

Watching a match costs most of the time and money of an analysis. If a later step fails, or the
service stops, the next analysis takes the answers it would only pay for again. An answer counts
only if everything it depends on is still the same: the review video, the model, the way the video
is cut, and the prompt.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.media.ffmpeg_client import VideoChunk, VideoProbeResult
from video_analyzer.pass1.gemini_client import prompt_sha256
from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.dual_vision import PhysicalChunkResult
from video_analyzer.studio.errors import StudioError
from video_analyzer.studio.project_files import PASS1_CACHE_DIRNAME, cached_chunk_name
from video_analyzer.studio.project_models import StudioSegmentMap
from video_analyzer.studio.project_store import StudioProjectStore

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION: Literal["1.0"] = "1.0"


class CachedChunk(CamelCaseModel):
    """A stored answer together with what it belongs to."""

    schema_version: Literal["1.0"] = CACHE_SCHEMA_VERSION
    fingerprint: str
    chunk_index: int
    start_sec: float
    end_sec: float
    prompt_sha256: str
    answer: PhysicalChunkResult


class Pass1Cache:
    """The stored answers of one project."""

    def __init__(self, projects: StudioProjectStore, project_id: UUID) -> None:
        """Create the cache; :meth:`open` has to be called before it is used.

        Args:
            projects: Store that owns the folder of the project.
            project_id: Analysed project.
        """
        self._projects = projects
        self._project_id = project_id
        self._fingerprint = ""
        self._hits = 0
        self._lock = threading.Lock()

    @property
    def hits(self) -> int:
        """Number of answers that did not have to be paid for again."""
        return self._hits

    def open(self, fingerprint: str, chunk_count: int) -> None:
        """Start an analysis and delete the answers that do not fit it.

        Args:
            fingerprint: Result of :func:`run_fingerprint`.
            chunk_count: Number of chunks of the video.
        """
        self._fingerprint = fingerprint
        self._hits = 0
        self._projects.drop_pass1_cache(
            self._project_id, [cached_chunk_name(fingerprint, i) for i in range(chunk_count)]
        )

    def load(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult | None:
        """Return the stored answer for a chunk, or ``None`` if there is no usable one."""
        try:
            stored = CachedChunk.model_validate_json(self._path_of(chunk).read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, StudioError, ValidationError) as exc:
            logger.warning(
                "The stored Pass 1 answer for chunk %d is not used (%s).",
                chunk.index,
                type(exc).__name__,
            )
            return None
        if _heading_of(stored) != _heading_of(self._entry(chunk, prompt, stored.answer)):
            return None
        with self._lock:
            self._hits += 1
        return stored.answer

    def save(self, chunk: VideoChunk, prompt: str, answer: PhysicalChunkResult) -> None:
        """Store an answer; the analysis goes on if that is not possible."""
        document = self._entry(chunk, prompt, answer).model_dump_json(by_alias=True)
        try:
            path = self._path_of(chunk)
            path.parent.mkdir(exist_ok=True)
            self._projects.write_own_file(
                self._project_id, document.encode("utf-8"), PASS1_CACHE_DIRNAME, path.name
            )
        except (OSError, StudioError) as exc:
            logger.warning(
                "The Pass 1 answer for chunk %d of Studio project %s is not kept: %s",
                chunk.index,
                self._project_id,
                exc,
            )

    def _path_of(self, chunk: VideoChunk) -> Path:
        name = cached_chunk_name(self._fingerprint, chunk.index)
        return self._projects.own_path(self._project_id, PASS1_CACHE_DIRNAME, name)

    def _entry(self, chunk: VideoChunk, prompt: str, answer: PhysicalChunkResult) -> CachedChunk:
        return CachedChunk(
            fingerprint=self._fingerprint,
            chunk_index=chunk.index,
            start_sec=chunk.start_sec,
            end_sec=chunk.end_sec,
            prompt_sha256=prompt_sha256(prompt),
            answer=answer,
        )


def run_fingerprint(
    video_path: Path,
    probe: VideoProbeResult,
    segment_map: StudioSegmentMap,
    request: Mapping[str, Any],
) -> str:
    """Return a digest of everything that all Pass 1 answers of one analysis depend on.

    Args:
        video_path: Review video; its size and its time of change tell it from another one.
        probe: Its technical metadata.
        segment_map: Clips that it was made of.
        request: Model, thinking level and the way the video is cut.

    Raises:
        OSError: The video cannot be read.
    """
    file = video_path.stat()
    identity = {
        "cache": CACHE_SCHEMA_VERSION,
        "answer": PhysicalChunkResult.model_json_schema(),
        "segmentMap": segment_map.model_dump(mode="json"),
        "probe": asdict(probe),
        "size": file.st_size,
        "modified": file.st_mtime_ns,
        "request": dict(request),
    }
    document = json.dumps(identity, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


def _heading_of(stored: CachedChunk) -> dict[str, Any]:
    return stored.model_dump(exclude={"answer"})
