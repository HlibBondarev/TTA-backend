"""Offline crop-quality filter over synthetic 256x256 contact sheets (#209)."""

from __future__ import annotations

from typing import Any

import numpy as np
import pytest

from tests.cap_ocr_support import (
    TILE,
    blurry_crop,
    build_sheet,
    jpeg_roundtrip,
    sharp_crop,
)
from video_analyzer.eval.cap_ocr_filter import (
    CropQualityFilter,
    apply_crop_filter,
    content_height,
    decode_sheet,
    measure_tiles,
    native_cap_heights,
    select_tiles,
    slice_contact_sheet,
    tile_sharpness,
)
from video_analyzer.pass2.tracker import compute_cap_crop_box
from video_analyzer.sport.profile import WATER_POLO_CAP_ZONE_GEOMETRY

PERMISSIVE = CropQualityFilter(min_native_height_px=0, min_sharpness=0.0, max_tiles=6)


def _sheet(crops: list[np.ndarray]) -> np.ndarray:
    return jpeg_roundtrip(build_sheet(crops))[1]


def _record(frames: list[int], boxes: dict[int, list[float]], frame_height: int = 2160) -> dict:
    return {
        "cropObservations": [
            {"frameIndex": 99, "videoTimeSec": 0.0, "status": "rejected", "reason": "MAX_CROPS"},
            *[{"frameIndex": f, "videoTimeSec": 0.0, "status": "selected"} for f in frames],
        ],
        "matchedTracklet": {"trackId": 7},
        "frameEvidence": {
            "frameWidth": 3840,
            "frameHeight": frame_height,
            "tracks": [
                {
                    "trackId": 3,
                    "observations": [{"frameIndex": f, "bbox": [0, 0, 10, 10]} for f in frames],
                },
                {
                    "trackId": 7,
                    "observations": [{"frameIndex": f, "bbox": b} for f, b in boxes.items()],
                },
            ],
        },
    }


@pytest.mark.parametrize("count", [1, 2, 3, 4, 5, 6])
def test_slice_contact_sheet_returns_one_tile_per_crop(count: int) -> None:
    sheet = _sheet([sharp_crop(100, 80, seed) for seed in range(count)])

    tiles = slice_contact_sheet(sheet)

    assert len(tiles) == count
    assert all(tile.shape == (TILE, TILE, 3) for tile in tiles)


def test_decode_sheet_rejects_garbage_bytes() -> None:
    with pytest.raises(ValueError, match="decodable"):
        decode_sheet(b"definitely not a jpeg")


def test_content_height_follows_the_crop_aspect_ratio_not_the_badge() -> None:
    tall = slice_contact_sheet(_sheet([sharp_crop(100, 80)]))[0]
    flat = slice_contact_sheet(_sheet([sharp_crop(100, 20)]))[0]

    # 100x80 scales by 2.56 to 256x205; 100x20 scales to 256x51 (centered, so no badge overlap).
    assert content_height(tall) == pytest.approx(205, abs=4)
    assert content_height(flat) == pytest.approx(51, abs=4)


def test_tile_sharpness_separates_sharp_from_blurry_tiles() -> None:
    sharp, blurry = slice_contact_sheet(_sheet([sharp_crop(100, 80), blurry_crop(100, 80)]))

    assert tile_sharpness(sharp) > 1000.0
    assert tile_sharpness(blurry) < 10.0


def test_tile_sharpness_ignores_the_badge() -> None:
    # A smooth crop must stay smooth even though the white digits of the badge are sharp.
    (tile,) = slice_contact_sheet(_sheet([blurry_crop(100, 100)]))

    assert tile_sharpness(tile) < 10.0


def test_select_tiles_drops_low_sharpness_and_small_height_tiles() -> None:
    sheet = _sheet(
        [
            sharp_crop(100, 80, 1),  # keep
            blurry_crop(100, 80),  # too blurry
            sharp_crop(100, 20, 3),  # too short (content height ~51)
            sharp_crop(100, 80, 4),  # keep
        ]
    )
    measures = measure_tiles(slice_contact_sheet(sheet))

    kept = select_tiles(measures, CropQualityFilter(100, 500.0, 6))

    assert kept == (1, 4)


def test_select_tiles_keeps_the_sharpest_tiles_in_sheet_order() -> None:
    sheet = _sheet([sharp_crop(100, 80, 1), blurry_crop(100, 80), sharp_crop(100, 80, 3)])
    measures = measure_tiles(slice_contact_sheet(sheet))
    sharpness = {m.tile_number: m.sharpness for m in measures}

    kept = select_tiles(measures, CropQualityFilter(0, 0.0, 2))

    top_two = sorted(sharpness, key=sharpness.get, reverse=True)[:2]
    assert kept == tuple(sorted(top_two))
    assert 2 not in kept


def test_apply_crop_filter_repacks_survivors_as_a_freshly_numbered_sheet() -> None:
    crops = [sharp_crop(100, 80, 1), blurry_crop(100, 80), sharp_crop(100, 80, 3)]
    sheet = _sheet(crops)
    originals = slice_contact_sheet(sheet)

    outcome = apply_crop_filter(sheet, CropQualityFilter(0, 500.0, 6))

    assert outcome.kept_tiles == (1, 3)
    assert not outcome.skipped_by_filter
    assert outcome.sheet_jpeg is not None
    repacked = slice_contact_sheet(decode_sheet(outcome.sheet_jpeg))
    assert len(repacked) == 2
    assert outcome.sheet_bgr is not None
    assert outcome.sheet_bgr.shape == (TILE, 2 * TILE, 3)
    # Below the badge the tile pixels are the originals' (up to JPEG noise).
    for new, old in zip(repacked, [originals[0], originals[2]], strict=True):
        diff = np.abs(new[48:].astype(int) - old[48:].astype(int)).mean()
        assert diff < 6.0
    # The badge of the second tile now reads #2 where it used to read #3.
    old_badge = originals[2][:31, :63].astype(int)
    new_badge = repacked[1][:31, :63].astype(int)
    assert np.abs(new_badge - old_badge).mean() > 1.0


def test_apply_crop_filter_with_no_survivor_returns_no_sheet() -> None:
    sheet = _sheet([blurry_crop(100, 80), blurry_crop(100, 60)])

    outcome = apply_crop_filter(sheet, CropQualityFilter(0, 5000.0, 3))

    assert outcome.skipped_by_filter
    assert outcome.sheet_jpeg is None
    assert outcome.kept_tiles == ()
    assert len(outcome.measures) == 2


def test_native_cap_heights_use_the_matched_track_and_selected_entries() -> None:
    boxes = {10: [100.0, 400.0, 200.0, 800.0], 11: [100.0, 400.0, 200.0, 600.0]}
    record = _record([10, 11], boxes)

    heights = native_cap_heights(record, 2)

    expected = [
        compute_cap_crop_box(tuple(boxes[f]), None, WATER_POLO_CAP_ZONE_GEOMETRY) for f in (10, 11)
    ]
    assert heights == pytest.approx([box[3] - box[1] for box in expected])
    assert heights[0] > heights[1]


def test_native_cap_heights_clip_to_the_frame() -> None:
    # The padded zone would run from above the frame (y < 0) to 1080 + something.
    record = _record([10], {10: [0.0, -40.0, 100.0, 300.0]}, frame_height=200)

    (height,) = native_cap_heights(record, 1)

    assert height is not None
    assert height <= 200.0


@pytest.mark.parametrize(
    "record",
    [None, {}, {"cropObservations": []}, {"cropObservations": [], "matchedTracklet": {}}],
)
def test_native_cap_heights_are_unknown_without_metadata(record: Any) -> None:
    assert native_cap_heights(record, 2) == [None, None]


def test_native_cap_heights_are_unknown_when_tile_and_selected_counts_differ() -> None:
    record = _record([10, 11], {10: [0, 0, 100, 300], 11: [0, 0, 100, 300]})

    assert native_cap_heights(record, 3) == [None, None, None]


def test_native_cap_heights_are_unknown_for_a_frame_missing_from_the_track() -> None:
    record = _record([10, 11], {10: [0, 0, 100, 300]})

    heights = native_cap_heights(record, 2)

    assert heights[0] is not None
    assert heights[1] is None


def test_filter_prefers_native_height_over_the_in_tile_proxy() -> None:
    sheet = _sheet([sharp_crop(100, 80, 1), sharp_crop(100, 80, 2)])
    # Both tiles look tall in-tile, but the first track box gives a tiny native crop.
    record = _record([10, 11], {10: [0.0, 0.0, 40.0, 40.0], 11: [0.0, 0.0, 200.0, 1000.0]})

    outcome = apply_crop_filter(sheet, CropQualityFilter(100, 0.0, 6), record)

    assert outcome.kept_tiles == (2,)
    assert outcome.measures[0].native_height_px is not None
    assert outcome.measures[0].height_px < 100 <= outcome.measures[1].height_px


def test_filter_falls_back_to_content_height_without_metadata() -> None:
    sheet = _sheet([sharp_crop(100, 80, 1), sharp_crop(100, 20, 2)])

    outcome = apply_crop_filter(sheet, CropQualityFilter(100, 0.0, 6), record=None)

    assert outcome.kept_tiles == (1,)
    assert outcome.measures[0].native_height_px is None


@pytest.mark.parametrize(
    "kwargs",
    [
        {"min_native_height_px": -1, "min_sharpness": 0.0, "max_tiles": 3},
        {"min_native_height_px": 0, "min_sharpness": -1.0, "max_tiles": 3},
        {"min_native_height_px": 0, "min_sharpness": 0.0, "max_tiles": 0},
    ],
)
def test_crop_quality_filter_rejects_invalid_settings(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CropQualityFilter(**kwargs)


def test_permissive_filter_keeps_every_tile() -> None:
    sheet = _sheet([sharp_crop(100, 80, 1), blurry_crop(100, 80)])

    assert apply_crop_filter(sheet, PERMISSIVE).kept_tiles == (1, 2)


def test_decode_sheet_rejects_empty_bytes_with_a_value_error() -> None:
    with pytest.raises(ValueError, match="empty"):
        decode_sheet(b"")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda r: r["frameEvidence"].update(tracks=None),
        lambda r: r["frameEvidence"]["tracks"][1].update(observations=None),
        lambda r: r["frameEvidence"]["tracks"][1].update(observations=["x", 3, None]),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(bbox=None),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(bbox=[1, 2, 3]),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(bbox=["a", 2, 3, 4]),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(frameIndex="10"),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(
            bbox=[0, 0, 10**400, 5]
        ),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(
            bbox=[0, 0, float("inf"), 5]
        ),
        lambda r: r["frameEvidence"]["tracks"][1]["observations"][0].update(
            bbox=[0, float("nan"), 10, 5]
        ),
    ],
)
def test_native_cap_heights_treat_malformed_metadata_as_unknown(mutate: Any) -> None:
    record = _record([10], {10: [0.0, 0.0, 100.0, 300.0]})
    mutate(record)

    assert native_cap_heights(record, 1) == [None]


@pytest.mark.parametrize("frame_height", [10**400, float("inf"), float("nan"), -5, 0, True, "2160"])
def test_native_cap_heights_ignore_an_unusable_frame_height(frame_height: Any) -> None:
    box = [0.0, 0.0, 100.0, 300.0]
    record = _record([10], {10: box})
    record["frameEvidence"]["frameHeight"] = frame_height
    unclipped = _record([10], {10: box}, frame_height=10**6)

    # The height is computed without clipping, exactly as when the frame is very tall.
    assert native_cap_heights(record, 1) == native_cap_heights(unclipped, 1)
