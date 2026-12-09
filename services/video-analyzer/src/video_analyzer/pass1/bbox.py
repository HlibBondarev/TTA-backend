"""Pure validation of normalized actor boxes shared by Pass 1, the verifier and back-tracking.

Gemini reports the acting player's box as ``[x1, y1, x2, y2]`` fractions of the frame. Pass 2
reads that box as its spatial hint, so a malformed box must be discarded (``None``) rather than
crash the matcher or point it at the wrong place.
"""

from __future__ import annotations

from collections.abc import Sequence
from math import isfinite

BBOX_VALUES: int = 4
"""A normalized box has exactly ``[x1, y1, x2, y2]``."""
BBOX_DECIMALS: int = 4
"""Box coordinates are rounded to this many decimals."""


def normalize_bbox(bbox: Sequence[float] | None) -> list[float] | None:
    """Return a valid normalized ``[x1, y1, x2, y2]`` box, or ``None`` for a malformed one.

    Every value must be a finite number; values are clamped to ``[0.0, 1.0]`` and rounded, and
    the clamped box must keep ``x1 < x2`` and ``y1 < y2``.

    Args:
        bbox: The reported box, possibly ``None`` or malformed.

    Returns:
        The clamped and rounded box, or ``None`` when ``bbox`` is missing or invalid.
    """
    if bbox is None or isinstance(bbox, (str, bytes)) or len(bbox) != BBOX_VALUES:
        return None
    try:
        values = [float(value) for value in bbox]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(value) for value in values):
        return None
    x1, y1, x2, y2 = (round(max(0.0, min(1.0, value)), BBOX_DECIMALS) for value in values)
    if x2 <= x1 or y2 <= y1:
        return None
    return [x1, y1, x2, y2]


def clip_time_to_video_time(
    clip_offset_sec: float | None, clip_start_sec: float, clip_end_sec: float
) -> float | None:
    """Convert a clip-relative time into absolute video time, or ``None`` when out of the clip.

    Args:
        clip_offset_sec: Seconds from the start of the clip, possibly ``None``.
        clip_start_sec: Absolute video time of the clip start.
        clip_end_sec: Absolute video time of the clip end.

    Returns:
        ``clip_start_sec + clip_offset_sec`` rounded to milliseconds when the offset is a finite
        value within ``[0.0, clip_end_sec - clip_start_sec]``, else ``None``.
    """
    if clip_offset_sec is None or not isfinite(clip_offset_sec):
        return None
    if not 0.0 <= clip_offset_sec <= clip_end_sec - clip_start_sec:
        return None
    return round(clip_start_sec + clip_offset_sec, 3)
