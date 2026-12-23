"""Native-resolution crops behind a moment of the review video (#277)."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from tests.studio_support import (
    HLG,
    FakeFFmpeg,
    make_clip,
    make_segment,
    make_segment_map,
    source_file,
)
from video_analyzer.studio import loupe as loupe_module
from video_analyzer.studio.errors import (
    StudioCropError,
    StudioLoupeBusyError,
    StudioSourceMissingError,
    StudioTimeRangeError,
)
from video_analyzer.studio.loupe import NativeCrop, StudioCropRequest, StudioLoupe
from video_analyzer.studio.project_models import StudioSegmentMap


@pytest.fixture
def segment_map(tmp_path: Path) -> StudioSegmentMap:
    """A 4K60 HLG clip of 10 s, then a 4:3 clip of 5 s between black bars."""
    wide = make_clip(source_file(tmp_path, "1-період.MOV"), 1)
    narrow = make_clip(source_file(tmp_path, "4-період.MOV"), 4)
    return make_segment_map(
        make_segment(wide, 0.0, 10.0, source_color_transfer=HLG, source_video_stream_index=1),
        make_segment(
            narrow,
            10.0,
            15.0,
            1,
            source_width=1440,
            source_height=1080,
            source_fps=25.0,
            content_box_normalized=(0.125, 0.0, 0.875, 1.0),
        ),
    )


@pytest.fixture
def ffmpeg() -> FakeFFmpeg:
    return FakeFFmpeg()


def _crop(ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap, **request: Any) -> NativeCrop:
    return StudioLoupe(ffmpeg).crop(segment_map, StudioCropRequest(**request))  # type: ignore[arg-type]


def _decode(crop: NativeCrop) -> np.ndarray:
    image = cv2.imdecode(np.frombuffer(crop.image, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image is not None
    return image


def test_crop_shows_the_native_pixels_of_the_right_clip(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap
) -> None:
    crop = _crop(ffmpeg, segment_map, video_time_sec=4.0, x=0.4, y=0.4, w=0.2, h=0.2)

    assert crop.crop_rect == (1536, 864, 768, 432)
    assert (crop.width, crop.height, crop.media_type) == (768, 432, "image/jpeg")
    assert _decode(crop).shape == (432, 768, 3)
    assert crop.image.startswith(b"\xff\xd8")
    assert (crop.source_path.name, crop.period_number) == ("1-період.MOV", 1)
    assert crop.source_offset_sec == pytest.approx(4.0)
    (call,) = ffmpeg.crops
    assert call["time"] == pytest.approx(4.0 - 0.5 / 60)
    assert call["size"] is None
    assert (call["color_transfer"], call["video_stream_index"]) == (HLG, 1)


def test_black_bars_and_the_clip_offset_are_taken_into_account(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap
) -> None:
    crop = _crop(ffmpeg, segment_map, video_time_sec=12.0, x=0.5, y=0.5, w=0.25, h=0.25)

    assert crop.crop_rect == (720, 540, 480, 270)
    assert crop.source_offset_sec == pytest.approx(2.0)
    assert crop.period_number == 4


def test_large_crop_is_downscaled_and_can_be_lossless(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap
) -> None:
    crop = _crop(ffmpeg, segment_map, video_time_sec=0.0, max_output_size=640, format="png")

    assert crop.crop_rect == (0, 0, 3840, 2160)
    assert (crop.width, crop.height, crop.media_type) == (640, 360, "image/png")
    assert crop.image.startswith(b"\x89PNG")
    assert (_decode(crop) == 90).all()
    assert ffmpeg.crops[0]["size"] == (640, 360)


def test_jpeg_quality_changes_the_size(segment_map: StudioSegmentMap) -> None:
    noise = np.random.default_rng(277).integers(0, 256, (432, 768, 3), dtype=np.uint8)
    sizes = []
    for quality in (50, 100):
        ffmpeg = FakeFFmpeg()
        ffmpeg.frames = [noise]
        sizes.append(len(_crop(ffmpeg, segment_map, video_time_sec=1.0, quality=quality).image))

    assert sizes[0] < sizes[1]


@pytest.mark.parametrize(
    ("video_time", "frame_time"),
    [
        (0.0, 0.0),
        # Between two review frames the earlier one is on the screen.
        (2.05, 61 / 30),
        # Exactly on a frame, but one bit below it as a floating-point number.
        (0.7, 21 / 30),
        # Players round the duration up, so a little more than the end is still the last frame.
        (15.0, 5.0 - 1 / 30),
        (15.09, 5.0 - 1 / 30),
    ],
)
def test_crop_shows_the_frame_that_is_on_the_screen(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap, video_time: float, frame_time: float
) -> None:
    crop = _crop(ffmpeg, segment_map, video_time_sec=video_time)

    assert crop.source_offset_sec == pytest.approx(frame_time, abs=1e-6)


def test_time_after_the_end_is_rejected(ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap) -> None:
    with pytest.raises(StudioTimeRangeError, match="between 0 and 15.000"):
        _crop(ffmpeg, segment_map, video_time_sec=15.2)
    assert ffmpeg.crops == []


def test_end_of_a_variable_frame_rate_clip_falls_back_to_its_last_frame(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap
) -> None:
    ffmpeg.frames = [None, np.zeros((1080, 1440, 3), dtype=np.uint8)]

    crop = _crop(ffmpeg, segment_map, video_time_sec=14.99, max_output_size=2048)

    assert (crop.width, crop.height) == (1440, 1080)
    first, second = (call["time"] for call in ffmpeg.crops)
    assert second == pytest.approx(first - 0.5)


@pytest.mark.parametrize(
    ("frames", "message"),
    [
        ([None, None], "'1-період.MOV' has no frame at 3.000 s"),
        ([RuntimeError("moov atom not found")], "could not be decoded: moov atom not found"),
        ([TimeoutError("timed out")], "could not be decoded: timed out"),
    ],
)
def test_undecodable_frame_is_a_crop_error(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap, frames: list[Any], message: str
) -> None:
    ffmpeg.frames = frames

    with pytest.raises(StudioCropError) as error:
        _crop(ffmpeg, segment_map, video_time_sec=3.0)

    assert message in str(error.value)


def test_failed_image_encoding_is_a_crop_error(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loupe_module.cv2, "imencode", lambda *_: (False, None))

    with pytest.raises(StudioCropError, match="could not be encoded as png"):
        _crop(ffmpeg, segment_map, video_time_sec=0.0, format="png")


def test_missing_source_clip_has_its_own_error(
    ffmpeg: FakeFFmpeg, segment_map: StudioSegmentMap
) -> None:
    Path(segment_map.segments[0].source_path).unlink()

    with pytest.raises(StudioSourceMissingError, match="1-період.MOV"):
        _crop(ffmpeg, segment_map, video_time_sec=0.0)


def test_number_of_parallel_decoders_is_limited(segment_map: StudioSegmentMap) -> None:
    lock, running, peak = threading.Lock(), 0, 0

    class SlowFFmpeg(FakeFFmpeg):
        def extract_cropped_frame_at(self, *args: Any, **options: Any) -> np.ndarray | None:
            nonlocal running, peak
            with lock:
                running += 1
                peak = max(peak, running)
            time.sleep(0.02)
            with lock:
                running -= 1
            return super().extract_cropped_frame_at(*args, **options)

    loupe = StudioLoupe(SlowFFmpeg(), max_crops_at_once=2)  # type: ignore[arg-type]
    request = StudioCropRequest(video_time_sec=1.0, w=0.1, h=0.1)
    with ThreadPoolExecutor(max_workers=6) as executor:
        crops = list(executor.map(lambda _: loupe.crop(segment_map, request), range(6)))

    assert len(crops) == 6
    assert peak == 2


def test_crop_is_refused_when_too_many_are_waiting(
    segment_map: StudioSegmentMap, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoding, decoded = threading.Event(), threading.Event()

    class BlockedFFmpeg(FakeFFmpeg):
        def extract_cropped_frame_at(self, *args: Any, **options: Any) -> np.ndarray | None:
            decoding.set()
            decoded.wait(10)
            return super().extract_cropped_frame_at(*args, **options)

    monkeypatch.setattr(loupe_module, "MAX_WAITING_CROPS", 0)
    loupe = StudioLoupe(BlockedFFmpeg(), max_crops_at_once=1)  # type: ignore[arg-type]
    request = StudioCropRequest(video_time_sec=1.0, w=0.1, h=0.1)
    with ThreadPoolExecutor(max_workers=1) as executor:
        running = executor.submit(loupe.crop, segment_map, request)
        assert decoding.wait(5)

        with pytest.raises(StudioLoupeBusyError, match="retry in a moment"):
            loupe.crop(segment_map, request)
        decoded.set()

    # Finished crops make room for new ones, failed ones too.
    assert running.result().period_number == 1
    late = StudioCropRequest(video_time_sec=99.0)
    for _ in range(2):
        with pytest.raises(StudioTimeRangeError):
            loupe.crop(segment_map, late)
    assert loupe.crop(segment_map, request).period_number == 1


@pytest.mark.parametrize(
    "values",
    [
        {"video_time_sec": -0.1},
        {"video_time_sec": float("nan")},
        {"video_time_sec": float("inf")},
        {"x": 1.1},
        {"y": -0.1},
        {"w": 0.0},
        {"h": 1.01},
        {"max_output_size": 63},
        {"max_output_size": 2049},
        {"format": "webp"},
        {"quality": 49},
        {"quality": 101},
    ],
)
def test_request_limits(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StudioCropRequest(**({"video_time_sec": 0.0} | values))
