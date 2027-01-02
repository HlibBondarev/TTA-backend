"""Asks for all chunks of Pass 1 in one Gemini batch job (#291)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from video_analyzer.gemini.batch_client import BatchRequest
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.studio.batch_session import PASS1_STAGE, BatchStage, StudioBatchSession
from video_analyzer.studio.batch_state import item_key
from video_analyzer.studio.dual_vision import GeminiDualPass1Analyzer, PhysicalChunkResult
from video_analyzer.studio.errors import StudioVisionModelError
from video_analyzer.studio.pass1_cache import Pass1Cache
from video_analyzer.studio.physical_timeline import ChunkAnswer

ChunkQuestion = tuple[VideoChunk, str]
"""A chunk and the prompt for it."""


def ask_in_batch(
    analyzer: GeminiDualPass1Analyzer,
    batches: StudioBatchSession,
    questions: Sequence[ChunkQuestion],
    cache: Pass1Cache | None,
    identity: Mapping[str, Any],
    on_answer: Callable[[], None],
) -> list[ChunkAnswer]:
    """Return the answers for all chunks, in their order.

    Stored answers are taken first, and every new one is stored before anything else can fail.

    Args:
        analyzer: Builds the requests and reads the answers.
        batches: Batch jobs of the analysis.
        questions: All chunks of the video.
        cache: Answers of an analysis that has not finished.
        identity: The way the video was cut, and everything else that all answers depend on.
        on_answer: Called for every answer.

    Raises:
        StudioVisionModelError: Some chunks got no usable answer. The others are stored, so the
            next analysis only asks for these again.
    """
    answers: dict[int, PhysicalChunkResult] = {}
    open_questions: dict[str, ChunkQuestion] = {}
    for chunk, prompt in questions:
        stored = cache.load(chunk, prompt) if cache is not None else None
        if stored is None:
            open_questions[_key_of(chunk, prompt)] = (chunk, prompt)
        else:
            answers[chunk.index] = stored
            on_answer()

    def build(key: str) -> BatchRequest:
        return analyzer.batch_request(key, *open_questions[key])

    def parse(key: str, response: Any) -> PhysicalChunkResult:
        return analyzer.read_batch_answer(response, open_questions[key][0])

    stage = BatchStage(PASS1_STAGE, analyzer.model_name, analyzer.resilience, identity)
    errors: list[str] = []
    for found in batches.run(stage, list(open_questions), build, parse) if open_questions else ():
        chunk, prompt = open_questions[found.key]
        if found.value is None:
            errors.append(f"chunk {chunk.index}: {found.error}")
            continue
        answer = found.value.model_copy(update={"token_usage": found.usage})
        if cache is not None:
            cache.save(chunk, prompt, answer)
        answers[chunk.index] = answer
        on_answer()
    if errors:
        raise StudioVisionModelError(
            f"{len(errors)} of {len(questions)} chunks got no usable answer from the Gemini batch "
            f"({errors[0]}). Start the analysis again to ask only for these."
        )
    return [(chunk, answers[chunk.index]) for chunk, _ in questions]


def _key_of(chunk: VideoChunk, prompt: str) -> str:
    return item_key(f"chunk-{chunk.index:04d}", chunk.start_sec, chunk.end_sec, prompt)
