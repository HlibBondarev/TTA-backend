"""Pure frame geometry of the review video and of native-resolution crops.

All pixel sizes and offsets are even: chroma-subsampled video cannot store odd ones, and FFmpeg
would silently round them, so the stored boxes would no longer match the picture.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from video_analyzer.media.ffmpeg_client import MIN_FRAME_SIZE, PixelRect
from video_analyzer.studio.project_models import NormalizedBox

MAX_REVIEW_HEIGHT = 1080
# Rounding to even pixels may change a size by this much without a visible change of its shape.
_SAME_SHAPE_TOLERANCE_PX = 2
# Hides floating-point noise such as 384.00000000000006 before rounding outwards.
_PIXEL_DECIMALS = 6


def even_size(value: float, limit: int) -> int:
    """Return the nearest even size that is at least two pixels and not above ``limit``."""
    return max(MIN_FRAME_SIZE, min(2 * round(value / 2), limit - limit % 2))


def review_canvas(width: int, height: int) -> tuple[int, int]:
    """Return the review size for a clip: same shape, at most 1080 pixels high, never upscaled."""
    scale = min(1.0, MAX_REVIEW_HEIGHT / height)
    return even_size(width * scale, width), even_size(height * scale, height)


def fit_into_canvas(width: int, height: int, canvas_width: int, canvas_height: int) -> PixelRect:
    """Return where a clip goes on the canvas: all of it for the same shape, else centred."""
    scale = min(canvas_width / width, canvas_height / height)
    fitted_width = even_size(width * scale, canvas_width)
    fitted_height = even_size(height * scale, canvas_height)
    spare_width, spare_height = canvas_width - fitted_width, canvas_height - fitted_height
    if max(spare_width, spare_height) <= _SAME_SHAPE_TOLERANCE_PX:
        return 0, 0, canvas_width, canvas_height
    return 2 * (spare_width // 4), 2 * (spare_height // 4), fitted_width, fitted_height


def normalized_box(rect: PixelRect, canvas_width: int, canvas_height: int) -> NormalizedBox:
    """Convert a pixel rectangle on the canvas to ``(x0, y0, x1, y1)`` fractions."""
    x, y, width, height = rect
    return (
        x / canvas_width,
        y / canvas_height,
        (x + width) / canvas_width,
        (y + height) / canvas_height,
    )


def native_crop_rect(
    box: tuple[float, float, float, float],
    content_box: NormalizedBox,
    source_width: int,
    source_height: int,
) -> PixelRect:
    """Map a region of the review frame to native source pixels.

    Args:
        box: ``(x, y, width, height)`` as fractions of the review frame.
        content_box: Place of the clip inside the review frame.
        source_width: Native display width of the source clip.
        source_height: Native display height of the source clip.

    Returns:
        A rectangle inside the source frame that covers the region, at least 2x2 pixels. Parts of
        the region on black bars are cut off.
    """
    x, y, width, height = box
    x0, y0, x1, y1 = content_box
    left, crop_width = _native_span(x, width, (x0, x1), source_width)
    top, crop_height = _native_span(y, height, (y0, y1), source_height)
    return left, top, crop_width, crop_height


def union_rect(rects: Sequence[PixelRect]) -> PixelRect:
    """Return the smallest rectangle that covers all others; even ones give an even one."""
    left = min(x for x, _, _, _ in rects)
    top = min(y for _, y, _, _ in rects)
    right = max(x + width for x, _, width, _ in rects)
    bottom = max(y + height for _, y, _, height in rects)
    return left, top, right - left, bottom - top


def _native_span(
    start: float, size: float, content: tuple[float, float], source_size: int
) -> tuple[int, int]:
    """Map one axis of a review region to an even ``(offset, size)`` in source pixels."""
    content_start, content_end = content
    pixels_per_unit = source_size / (content_end - content_start)
    low = round((start - content_start) * pixels_per_unit, _PIXEL_DECIMALS)
    high = round((start + size - content_start) * pixels_per_unit, _PIXEL_DECIMALS)
    limit = max(MIN_FRAME_SIZE, source_size - source_size % 2)
    first = 2 * math.floor(min(max(low, 0), limit - MIN_FRAME_SIZE) / 2)
    last = 2 * math.ceil(min(max(high, first + MIN_FRAME_SIZE), limit) / 2)
    return first, last - first


def downscaled_size(width: int, height: int, max_size: int) -> tuple[int, int] | None:
    """Return the size that fits ``max_size``, or ``None`` when the image already fits."""
    longest = max(width, height)
    if longest <= max_size:
        return None
    scale = max_size / longest
    return even_size(width * scale, max_size), even_size(height * scale, max_size)
