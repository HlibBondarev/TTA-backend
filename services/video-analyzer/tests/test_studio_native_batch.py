"""Native cap crops of one player, cut with a single decoder (#285)."""

from __future__ import annotations

import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from tests.studio_analysis_support import seen
from tests.studio_support import (
    HLG,
    FakeFFmpeg,
    make_clip,
    make_segment,
    make_segment_map,
    source_file,
)
from tests.test_studio_analyzer import open_play
from video_analyzer.media import ffmpeg_client as ffmpeg_module
from video_analyzer.media.ffmpeg_client import (
    HDR_TO_SDR_FILTER,
    FFmpegCancelledError,
    FFmpegClient,
    PixelRect,
)
from video_analyzer.studio.errors import (
    StudioCropError,
    StudioError,
    StudioLoupeBusyError,
    StudioSourceMissingError,
)
from video_analyzer.studio.geometry import union_rect
from video_analyzer.studio.loupe import StudioCropRequest, StudioLoupe
from video_analyzer.studio.project_models import StudioSegmentMap

FFMPEG = shutil.which("ffmpeg") or ""
RECT: PixelRect = (200, 100, 320, 240)


@pytest.fixture
def segment_map(tmp_path: Path) -> StudioSegmentMap:
    """Two 4K60 clips of 10 s; the first one is HDR."""
    first, second = (make_clip(source_file(tmp_path, f"{n}.MOV"), n) for n in (1, 2))
    return make_segment_map(
        make_segment(first, 0.0, 10.0, source_color_transfer=HLG, source_video_stream_index=1),
        make_segment(second, 10.0, 20.0, 1),
    )


def _request(time_sec: float, x: float = 0.4, y: float = 0.4, **values: Any) -> StudioCropRequest:
    return StudioCropRequest(video_time_sec=time_sec, x=x, y=y, **({"w": 0.05, "h": 0.1} | values))


def _picture(width: int, height: int) -> np.ndarray:
    return np.random.default_rng(285).integers(0, 256, (height, width, 3), dtype=np.uint8)


# --------------------------------------------------------------------- the Loupe


def test_a_batch_reads_one_area_and_cuts_every_box_out_of_it(
    segment_map: StudioSegmentMap,
) -> None:
    ffmpeg: Any = FakeFFmpeg()
    area = (1536, 864, 384, 432)
    pictures = [_picture(384, 432), _picture(384, 432)[::-1]]
    ffmpeg.batch_result = pictures
    cancel_event = threading.Event()

    # The later moment comes first, and one frame is wanted twice.
    images = StudioLoupe(ffmpeg).crop_together(
        segment_map,
        [_request(5.0), _request(4.0), _request(4.0, x=0.45, y=0.5)],
        cancel_event,
    )

    (batch,) = ffmpeg.batches
    assert ffmpeg.crops == []
    assert batch["times"] == pytest.approx([4.0 - 0.5 / 60, 5.0 - 0.5 / 60])
    assert batch["rect"] == area
    assert (batch["color_transfer"], batch["video_stream_index"]) == (HLG, 1)
    assert batch["cancel_event"] is cancel_event
    assert np.array_equal(images[0], pictures[1][0:216, 0:192])
    assert np.array_equal(images[1], pictures[0][0:216, 0:192])
    assert np.array_equal(images[2], pictures[0][216:432, 192:384])


def test_a_large_crop_of_a_batch_is_downscaled(segment_map: StudioSegmentMap) -> None:
    ffmpeg: Any = FakeFFmpeg()

    (image,) = StudioLoupe(ffmpeg).crop_together(
        segment_map, [_request(4.0, 0.0, 0.0, w=1.0, h=1.0, max_output_size=640)]
    )

    assert image.shape == (360, 640, 3)


@pytest.mark.parametrize(
    ("result", "message"),
    [
        ([], "has only 0 of 2 frames"),
        ([np.zeros((216, 192, 3), np.uint8)], "has only 1 of 2 frames"),
        (RuntimeError("moov atom not found"), "could not be decoded: moov atom not found"),
        (TimeoutError("timed out"), "could not be decoded: timed out"),
    ],
)
def test_an_incomplete_batch_is_a_crop_error(
    segment_map: StudioSegmentMap, result: Any, message: str
) -> None:
    ffmpeg: Any = FakeFFmpeg()
    ffmpeg.batch_result = result
    loupe, requests = StudioLoupe(ffmpeg), [_request(4.0), _request(5.0)]

    with pytest.raises(StudioCropError, match=message):
        loupe.crop_together(segment_map, requests)


def test_a_batch_has_to_stay_in_one_clip(segment_map: StudioSegmentMap) -> None:
    ffmpeg: Any = FakeFFmpeg()
    loupe, requests = StudioLoupe(ffmpeg), [_request(9.0), _request(11.0)]

    with pytest.raises(StudioCropError, match="one source clip"):
        loupe.crop_together(segment_map, requests)
    assert ffmpeg.batches == []


def test_a_batch_needs_its_source_clip(segment_map: StudioSegmentMap) -> None:
    ffmpeg: Any = FakeFFmpeg()
    loupe, requests = StudioLoupe(ffmpeg), [_request(4.0)]
    Path(segment_map.segments[0].source_path).unlink()

    with pytest.raises(StudioSourceMissingError):
        loupe.crop_together(segment_map, requests)


def test_a_cancelled_batch_is_no_crop_error(segment_map: StudioSegmentMap) -> None:
    ffmpeg: Any = FakeFFmpeg()
    ffmpeg.batch_result = FFmpegCancelledError("cancelled")
    loupe, requests = StudioLoupe(ffmpeg), [_request(4.0)]

    with pytest.raises(FFmpegCancelledError):
        loupe.crop_together(segment_map, requests)


def test_a_batch_takes_one_slot_and_gives_it_back(segment_map: StudioSegmentMap) -> None:
    slots = threading.BoundedSemaphore(1)
    held: list[bool] = []

    class SlotFFmpeg(FakeFFmpeg):
        def extract_cropped_frames(self, *args: Any, **options: Any) -> list[np.ndarray]:
            held.append(not slots.acquire(blocking=False))
            return super().extract_cropped_frames(*args, **options)

    ffmpeg: Any = SlotFFmpeg()
    loupe = StudioLoupe(ffmpeg, 1, 0, slots)

    for _ in range(2):
        loupe.crop_together(segment_map, [_request(4.0), _request(5.0)])

    assert held == [True, True]
    assert slots.acquire(blocking=False)


def test_a_batch_is_refused_when_too_many_crops_are_waiting(segment_map: StudioSegmentMap) -> None:
    refused: list[StudioError] = []

    class NestedFFmpeg(FakeFFmpeg):
        def extract_cropped_frames(self, *args: Any, **options: Any) -> list[np.ndarray]:
            try:
                loupe.crop_together(segment_map, [_request(4.0)])
            except StudioLoupeBusyError as exc:
                refused.append(exc)
            return super().extract_cropped_frames(*args, **options)

    ffmpeg: Any = NestedFFmpeg()
    loupe = StudioLoupe(ffmpeg, max_crops_at_once=1, max_waiting_crops=0)

    assert len(loupe.crop_together(segment_map, [_request(4.0)])) == 1
    assert len(refused) == 1


def test_the_area_covers_all_boxes() -> None:
    assert union_rect([(100, 200, 50, 60), (90, 220, 20, 80)]) == (90, 200, 60, 100)
    assert union_rect([(2, 4, 6, 8)]) == (2, 4, 6, 8)


# --------------------------------------------------------------------- the fallback


def test_a_failed_batch_is_replaced_by_single_crops(tmp_path: Path) -> None:
    source_file(tmp_path / "clips", "p1-0.mov")
    stage = open_play(tmp_path, seen(100.0, "STEAL"), sources=tmp_path / "clips")
    stage.ffmpeg.batch_result = RuntimeError("broken pipe")

    stage.analyze()

    (call,) = stage.resolver.calls
    assert len(stage.ffmpeg.batches) == 1
    assert len(stage.ffmpeg.crops) == len(call["crops"]) > 1
    # The fake FFmpeg paints every native crop in one color.
    assert all((crop.crop_bgr == 90).all() for crop in call["crops"])


def test_the_review_video_helps_when_the_source_cannot_be_read_at_all(tmp_path: Path) -> None:
    source_file(tmp_path / "clips", "p1-0.mov")
    stage = open_play(tmp_path, seen(100.0, "STEAL"), sources=tmp_path / "clips")
    stage.ffmpeg.batch_result = []
    stage.ffmpeg.frames = [RuntimeError("broken file")]

    stage.analyze()

    (call,) = stage.resolver.calls
    assert call["crops"]
    assert not any((crop.crop_bgr == 90).all() for crop in call["crops"])


# --------------------------------------------------------------------- FFmpeg


class RecordedStream:
    """Stands in for the pipe from FFmpeg and returns black frames."""

    command: list[str] = []

    def __init__(self, cmd: list[str], frame_bytes: int, **_: Any) -> None:
        type(self).command = cmd
        self._frames = [bytes(frame_bytes)] * 2

    def __enter__(self) -> RecordedStream:
        return self

    def __exit__(self, *_: Any) -> None:
        """Nothing to close."""

    def read_frame(self) -> bytes | None:
        return self._frames.pop() if self._frames else None

    def finish(self) -> None:
        """Nothing to wait for."""


@pytest.mark.parametrize("is_hdr", [True, False])
def test_one_command_crops_before_it_converts_the_colors(
    monkeypatch: pytest.MonkeyPatch, is_hdr: bool
) -> None:
    monkeypatch.setattr(ffmpeg_module, "_RawFrameStream", RecordedStream)
    monkeypatch.setattr(FFmpegClient, "_needs_tone_mapping", lambda *_: is_hdr)

    images = FFmpegClient().extract_cropped_frames(Path("a.mov"), [10.0, 11.5], RECT)

    command = RecordedStream.command
    filters = command[command.index("-vf") + 1]
    assert [image.shape for image in images] == [(240, 320, 3)] * 2
    assert command[command.index("-ss") + 1] == "10.000"
    assert command.index("-ss") < command.index("-t") < command.index("-i")
    assert command[command.index("-t") + 1] == "2.000"
    assert command[command.index("-frames:v") + 1] == "2"
    assert command.count("-i") == 1
    assert filters.startswith("select='")
    assert filters.index("select") < filters.index("crop=320:240:200:100")
    assert (HDR_TO_SDR_FILTER in filters) == is_hdr
    if is_hdr:
        assert filters.index("crop=") < filters.index(HDR_TO_SDR_FILTER)


@pytest.mark.parametrize(
    ("times", "rect"),
    [
        ([], RECT),
        ([2.0, 1.0], RECT),
        ([1.0, 1.0], RECT),
        ([1.0], (1, 0, 20, 20)),
        ([1.0], (0, 0, 0, 20)),
        ([1.0], (-2, 0, 20, 20)),
    ],
)
def test_useless_requests_are_refused(times: list[float], rect: PixelRect) -> None:
    client = FFmpegClient()
    video = Path("a.mov")

    with pytest.raises(ValueError, match="times_sec|crop_rect"):
        client.extract_cropped_frames(video, times, rect)


@pytest.fixture(scope="module")
def real_clip(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """4 s at 30 fps in which every frame looks different, with few keyframes."""
    path = tmp_path_factory.mktemp("batch") / "clip.mp4"
    source = ("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=4")
    encoder = ("-c:v", "libx264", "-preset", "ultrafast", "-g", "60", "-pix_fmt", "yuv420p")
    subprocess.run(
        [FFMPEG, "-y", "-v", "error", "-nostdin", *source, *encoder, str(path)],
        check=True,
        timeout=60,
    )
    return path


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("times", [[0.0, 0.5], [0.98, 1.0166, 2.35, 3.95], [2.4833]])
def test_a_real_batch_shows_the_same_pixels_as_single_crops(
    real_clip: Path, times: list[float]
) -> None:
    client = FFmpegClient()

    images = client.extract_cropped_frames(real_clip, times, RECT)

    singles = [client.extract_cropped_frame_at(real_clip, time_sec, RECT) for time_sec in times]
    assert len(images) == len(times)
    for image, single in zip(images, singles, strict=True):
        assert single is not None
        assert np.array_equal(image, single)
    assert len({image.tobytes() for image in images}) == len(times)


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_a_real_batch_after_the_end_is_incomplete(real_clip: Path) -> None:
    assert len(FFmpegClient().extract_cropped_frames(real_clip, [3.5, 9.0], RECT)) == 1


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_a_real_batch_can_be_cancelled(real_clip: Path) -> None:
    client = FFmpegClient()
    cancel_event = threading.Event()
    cancel_event.set()

    with pytest.raises(FFmpegCancelledError):
        client.extract_cropped_frames(real_clip, [0.5], RECT, cancel_event=cancel_event)
