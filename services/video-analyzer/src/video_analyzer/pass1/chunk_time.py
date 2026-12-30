"""Normalizes chunk offsets that the model wrote in another way than the prompt asks for."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.models import Pass1ChunkResult

ChunkResult = tuple[VideoChunk, Pass1ChunkResult]

_EPSILON_SEC: float = 1e-6
_TIME_DECIMALS: int = 3
_SEC_PER_MINUTE: float = 60.0
# "1:14" without its colon reads as 114.
_MINUTE_DIGITS: float = 100.0
# Overlapping chunks report one moment at most this far apart.
_CORROBORATION_SEC: float = 3.0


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
    that way. An answer that could also be right, or that fits the global timeline as well, is
    never changed; :func:`resolve_chunk_offsets` decides about the latter.

    Returns:
        The (possibly repaired) result and a warning if it was repaired.
    """
    offsets = _returned_offsets(result)
    if _looks_global(chunk, offsets) or not _looks_like_minute_digits(chunk, offsets):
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


def resolve_chunk_offsets(
    results: Sequence[ChunkResult],
) -> tuple[list[ChunkResult], list[str]]:
    """Make the offsets of all chunks count in seconds from the start of their clip (#285).

    ``110`` may be a second of the global timeline, or one minute and ten seconds of the clip.
    When all offsets of a chunk fit both readings, the chunks that overlap with it decide: they saw
    some of the same moments. Without such a hint the global timeline is the more likely mistake.

    Args:
        results: Every chunk with its answer.

    Returns:
        The chunks with their repaired answers in the same order, and a warning per repair.
    """
    resolved: dict[int, ChunkResult] = {}
    warnings: list[str] = []
    ambiguous: list[int] = []
    for position, (chunk, result) in enumerate(results):
        if _is_ambiguous(chunk, result):
            ambiguous.append(position)
            continue
        for repair in (restore_minute_offsets, normalize_chunk_result):
            result, notes = repair(chunk, result)
            warnings.extend(notes)
        resolved[position] = (chunk, result)
    for position in ambiguous:
        chunk, result = results[position]
        read, warning = _read_ambiguous(chunk, result, _moments(resolved.values()))
        warnings.append(warning)
        resolved[position] = (chunk, read)
    return [resolved[position] for position in range(len(results))], warnings


def _is_ambiguous(chunk: VideoChunk, result: Pass1ChunkResult) -> bool:
    offsets = _returned_offsets(result)
    return _looks_global(chunk, offsets) and _looks_like_minute_digits(chunk, offsets)


def _read_ambiguous(
    chunk: VideoChunk, result: Pass1ChunkResult, known_sec: Sequence[float]
) -> tuple[Pass1ChunkResult, str]:
    """Return the reading that more moments of the other chunks confirm, and a warning."""
    as_global = _with_offsets(result, lambda value: _shift(value, chunk.start_sec))
    as_minutes = _with_offsets(result, _from_minute_digits)
    for_global, for_minutes = (
        _count_confirmed(_moments([(chunk, reading)]), known_sec)
        for reading in (as_global, as_minutes)
    )
    is_minutes = for_minutes > for_global
    warning = (
        f"Chunk {chunk.index}: {len(_returned_offsets(result))} ambiguous Pass 1 offset(s) fit "
        "both the global timeline and minutes and seconds; read as "
        f"{'minutes and seconds' if is_minutes else 'global timeline'} (other chunks confirm "
        f"{for_minutes} as minutes and seconds, {for_global} as global timeline)."
    )
    return as_minutes if is_minutes else as_global, warning


def _moments(results: Iterable[ChunkResult]) -> list[float]:
    """Return when the video shows what the chunks report, except what lies outside their clips."""
    return [
        chunk.start_sec + offset
        for chunk, result in results
        for offset in _returned_offsets(result)
        if 0.0 <= offset <= chunk.end_sec - chunk.start_sec
    ]


def _count_confirmed(moments_sec: Iterable[float], known_sec: Sequence[float]) -> int:
    limit_sec = _CORROBORATION_SEC + _EPSILON_SEC
    return sum(any(abs(t - known) <= limit_sec for known in known_sec) for t in moments_sec)
