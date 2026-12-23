"""Review canvas, letterboxing and native crop rectangles (#277)."""

from __future__ import annotations

import pytest

from video_analyzer.studio.geometry import (
    downscaled_size,
    fit_into_canvas,
    native_crop_rect,
    normalized_box,
    review_canvas,
)
from video_analyzer.studio.project_models import FULL_FRAME

WHOLE = (0.0, 0.0, 1.0, 1.0)


@pytest.mark.parametrize(
    ("source", "canvas"),
    [
        ((3840, 2160), (1920, 1080)),
        ((6192, 4128), (1620, 1080)),
        ((2160, 3840), (608, 1080)),
        ((1920, 1080), (1920, 1080)),
        ((1280, 720), (1280, 720)),
        ((853, 479), (852, 478)),
        ((4096, 2160), (2048, 1080)),
    ],
)
def test_canvas_keeps_the_shape_and_is_never_larger_than_the_source(
    source: tuple[int, int], canvas: tuple[int, int]
) -> None:
    assert review_canvas(*source) == canvas


@pytest.mark.parametrize(
    ("source", "canvas", "rect"),
    [
        ((3840, 2160), (1920, 1080), (0, 0, 1920, 1080)),
        ((1280, 720), (1920, 1080), (0, 0, 1920, 1080)),
        # A difference of a rounding error must not produce a black line.
        ((1918, 1080), (1920, 1080), (0, 0, 1920, 1080)),
        ((1440, 1080), (1920, 1080), (240, 0, 1440, 1080)),
        ((2160, 3840), (1920, 1080), (656, 0, 608, 1080)),
        ((6192, 4128), (1920, 1080), (150, 0, 1620, 1080)),
        ((3840, 2160), (1620, 1080), (0, 84, 1620, 912)),
    ],
)
def test_clips_fill_the_canvas_or_are_centred_between_even_bars(
    source: tuple[int, int], canvas: tuple[int, int], rect: tuple[int, int, int, int]
) -> None:
    assert fit_into_canvas(*source, *canvas) == rect
    assert all(value % 2 == 0 for value in rect)


def test_content_box_is_the_exact_place_of_the_clip() -> None:
    assert normalized_box((0, 0, 1920, 1080), 1920, 1080) == FULL_FRAME
    assert normalized_box((240, 0, 1440, 1080), 1920, 1080) == (0.125, 0.0, 0.875, 1.0)


@pytest.mark.parametrize(
    ("box", "rect"),
    [
        (WHOLE, (0, 0, 3840, 2160)),
        ((0.4, 0.4, 0.2, 0.2), (1536, 864, 768, 432)),
        ((0.9, 0.9, 1.0, 1.0), (3456, 1944, 384, 216)),
        # Rounded outwards to even pixels, so the crop covers the whole region.
        ((0.0005, 0.0005, 0.001, 0.001), (0, 0, 6, 4)),
        # At least 2x2 pixels inside the frame, even for a point in the corner.
        ((1.0, 1.0, 0.0001, 0.0001), (3838, 2158, 2, 2)),
    ],
)
def test_review_region_is_mapped_to_native_pixels(
    box: tuple[float, float, float, float], rect: tuple[int, int, int, int]
) -> None:
    assert native_crop_rect(box, FULL_FRAME, 3840, 2160) == rect


@pytest.mark.parametrize(
    ("box", "rect"),
    [
        (WHOLE, (0, 0, 1440, 1080)),
        ((0.125, 0.0, 0.75, 1.0), (0, 0, 1440, 1080)),
        ((0.5, 0.5, 0.25, 0.25), (720, 540, 480, 270)),
        # The left half of the region lies on the black bar.
        ((0.0, 0.0, 0.25, 0.5), (0, 0, 240, 540)),
        # A region on the bar alone shows the nearest edge of the clip.
        ((0.0, 0.0, 0.05, 0.5), (0, 0, 2, 540)),
        ((0.95, 0.0, 0.05, 0.5), (1438, 0, 2, 540)),
    ],
)
def test_black_bars_are_not_part_of_a_native_crop(
    box: tuple[float, float, float, float], rect: tuple[int, int, int, int]
) -> None:
    pillarbox = normalized_box((240, 0, 1440, 1080), 1920, 1080)

    assert native_crop_rect(box, pillarbox, 1440, 1080) == rect


def test_native_crop_of_an_odd_sized_source_stays_inside_the_frame() -> None:
    assert native_crop_rect(WHOLE, FULL_FRAME, 853, 479) == (0, 0, 852, 478)


@pytest.mark.parametrize(
    ("size", "limit", "expected"),
    [
        ((768, 432), 1024, None),
        ((1024, 1024), 1024, None),
        ((3840, 2160), 1024, (1024, 576)),
        ((1080, 1920), 960, (540, 960)),
        ((3840, 2), 64, (64, 2)),
    ],
)
def test_only_crops_above_the_limit_are_downscaled(
    size: tuple[int, int], limit: int, expected: tuple[int, int] | None
) -> None:
    assert downscaled_size(*size, limit) == expected
