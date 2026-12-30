"""Normalizes chunk offsets that the model wrote in another way than the prompt asks for."""

from __future__ import annotations

from collections.abc import Callable

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.models import Pass1ChunkResult

_EPSILON_SEC: float = 1e-6
_TIME_DECIMALS: int = 3
_SEC_PER_MINUTE: float = 60.0
# "1:14" without its colon reads as 114.
_MINUTE_DIGITS: float = 100.0


def _returned_offsets(result: Pass1ChunkResult) -> list[float]:
    return [item.time_sec for item in result.period_events] + [
        item.time_sec for item in result.time_anchors
    ]


def _looks_global(chunk: VideoChunk, offsets: list[float]) -> bool:
    """Return True when every offset sits in the chunk's global window and one exceeds ``D``."""
    if chunk.start_sec <= 0.0 or not offsets:
        return False
    duration = max(0.0, chunk.end_sec - chunk.start_sec)
    exceeds_duration = any(value > duration + _EPSILON_SEC for value in offsets)
    inside_global_window = all(
        chunk.start_sec - _EPSILON_SEC <= value <= chunk.end_sec + _EPSILON_SEC for value in offsets
    )
    return exceeds_duration and inside_global_window


def _shift(value: float, start_sec: float) -> float:
    return round(max(0.0, value - start_sec), _TIME_DECIMALS)


def _from_minute_digits(value: float) -> float:
    """Read ``114.5`` as one minute and 14.5 seconds."""
    minutes, seconds = divmod(value, _MINUTE_DIGITS)
    return round(minutes * _SEC_PER_MINUTE + seconds, _TIME_DECIMALS)


def _looks_like_minute_digits(chunk: VideoChunk, offsets: list[float]) -> bool:
    """Return True when the offsets of a chunk only make sense as minutes and seconds.

    One of them lies outside the clip, none of them counts more than 59 seconds, and all of them
    lie inside the clip once they are read that way.
    """
    duration = max(0.0, chunk.end_sec - chunk.start_sec) + _EPSILON_SEC
    return (
        any(value > duration for value in offsets)
        and all(value % _MINUTE_DIGITS < _SEC_PER_MINUTE for value in offsets)
        and all(_from_minute_digits(value) <= duration for value in offsets)
    )


def _with_offsets(result: Pass1ChunkResult, convert: Callable[[float], float]) -> Pass1ChunkResult:
    return result.model_copy(
        update={
            "period_events": [
                event.model_copy(update={"time_sec": convert(event.time_sec)})
                for event in result.period_events
            ],
            "time_anchors": [
                anchor.model_copy(update={"time_sec": convert(anchor.time_sec)})
                for anchor in result.time_anchors
            ],
        }
    )


def restore_minute_offsets(
    chunk: VideoChunk, result: Pass1ChunkResult
) -> tuple[Pass1ChunkResult, list[str]]:
    """Repair an answer that writes ``1:14`` as ``114`` seconds (#285).

    Such an answer puts everything after the first minute 40 seconds too late, and loses what
    then seems to lie behind the end of the clip. A real match lost the end of a goal stoppage
    that way. An answer that could also be right is never changed.

    Returns:
        The (possibly repaired) result and a warning if it was repaired.
    """
    offsets = _returned_offsets(result)
    if not _looks_like_minute_digits(chunk, offsets):
        return result, []
    late = sum(value >= _MINUTE_DIGITS for value in offsets)
    warning = (
        f"Chunk {chunk.index}: read {late} Pass 1 offset(s) as minutes and seconds, because "
        f"{max(offsets):.3f}s lies outside the clip."
    )
    return _with_offsets(result, _from_minute_digits), [warning]


def normalize_chunk_result(
    chunk: VideoChunk, result: Pass1ChunkResult
) -> tuple[Pass1ChunkResult, list[str]]:
    """Convert global-timeline offsets to chunk-relative offsets when the model ignored the rule.

    The shift is applied to a chunk only when ``chunk.start_sec > 0``, at least one returned
    offset exceeds the clip duration, and every returned offset lies inside
    ``[chunk.start_sec, chunk.end_sec]``. In every other case the result is returned unchanged
    so the per-item out-of-range handling downstream keeps working as before.

    Returns:
        The (possibly shifted) result and the warnings describing the normalization.
    """
    offsets = _returned_offsets(result)
    if not _looks_global(chunk, offsets):
        return result, []
    shifted = _with_offsets(result, lambda value: _shift(value, chunk.start_sec))
    warning = (
        f"Chunk {chunk.index}: normalized {len(offsets)} Pass 1 offset(s) from the global "
        f"timeline to chunk-relative time (subtracted {chunk.start_sec:.3f}s)."
    )
    return shifted, [warning]
