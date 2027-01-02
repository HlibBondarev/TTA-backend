"""Shared builders and fakes of the Match Studio workspace tests (#277)."""

from __future__ import annotations

import re
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np

from tests.protocol_support import (
    FakeProtocolParser,
    image_base64,
    studio_payload,
    studio_snapshot,
)
from video_analyzer.media.ffmpeg_client import (
    FFmpegCancelledError,
    PixelRect,
    ReviewSegmentLayout,
    VideoProbeResult,
)
from video_analyzer.studio.project_models import (
    StudioPeriodClip,
    StudioProjectCreateRequest,
    StudioSegmentEntry,
    StudioSegmentMap,
    StudioStitchState,
)
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.protocol_models import ProtocolParseRequest, ProtocolParseResponse
from video_analyzer.studio.stitch_manager import StudioStitchManager

HLG = "arib-std-b67"
# Only a stitch that hangs takes this long; a real one can need over 10 s on a busy laptop.
_WAIT_TIMEOUT_SEC = 60.0
_WAIT_POLL_SEC = 0.005


def video_probe(**overrides: Any) -> VideoProbeResult:
    """Return the probe of a 10-second 4K60 clip with sound."""
    values: dict[str, Any] = {
        "duration_sec": 10.0,
        "width": 3840,
        "height": 2160,
        "fps": 60.0,
        "has_audio": True,
        "codec_name": "hevc",
        "video_stream_index": 0,
    }
    return VideoProbeResult(**(values | overrides))


def make_clip(path: Path | str, period: int = 1, order: int = 0, **values: Any) -> StudioPeriodClip:
    return StudioPeriodClip(
        period_number=period, order_in_period=order, local_path=str(path), **values
    )


def source_file(folder: Path, name: str) -> Path:
    """Create a file that stands for a source clip."""
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"source footage")
    return path


def create_request(
    clips: Iterable[StudioPeriodClip] = (), **overrides: Any
) -> StudioProjectCreateRequest:
    values: dict[str, Any] = {"studio_snapshot": studio_payload(), "period_clips": list(clips)}
    return StudioProjectCreateRequest(**(values | overrides))


def parsed_protocol() -> ProtocolParseResponse:
    """Return what ``POST /protocol/parse`` answers for the sample match."""
    request = ProtocolParseRequest(studio_snapshot=studio_snapshot(), image_base64=image_base64())
    return FakeProtocolParser().parse(request)


def make_segment(
    clip: StudioPeriodClip, start: float, end: float, index: int = 0, **overrides: Any
) -> StudioSegmentEntry:
    """Return the segment of a 4K60 source clip."""
    values: dict[str, Any] = {
        "segment_index": index,
        "clip_id": clip.clip_id,
        "period_number": clip.period_number,
        "order_in_period": clip.order_in_period,
        "source_path": clip.local_path,
        "source_duration_sec": end - start,
        "source_width": 3840,
        "source_height": 2160,
        "source_fps": 60.0,
        "stitched_start_sec": start,
        "stitched_end_sec": end,
    }
    return StudioSegmentEntry(**(values | overrides))


def link_folder(link: Path, target: Path) -> None:
    """Create a folder link; on Windows a junction, which needs no administrator rights."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def make_segment_map(*segments: StudioSegmentEntry, fps: float = 30.0) -> StudioSegmentMap:
    return StudioSegmentMap(
        total_duration_sec=segments[-1].stitched_end_sec,
        review_width=1920,
        review_height=1080,
        review_fps=fps,
        segments=list(segments),
    )


def wait_for_stitch(store: StudioProjectStore, project_id: UUID) -> StudioStitchState:
    """Wait until no stitch of the project is active and return its final state."""
    deadline = time.monotonic() + _WAIT_TIMEOUT_SEC
    while time.monotonic() < deadline:
        state = store.get(project_id).stitch_state
        if not state.is_active:
            return state
        time.sleep(_WAIT_POLL_SEC)
    raise AssertionError(f"The stitch of {project_id} did not end.")


def wait_until_stopped(manager: StudioStitchManager, project_id: UUID) -> None:
    """Wait until the worker is done with a stitch.

    The project is already completed a moment earlier, before the temp files are removed.
    """
    deadline = time.monotonic() + _WAIT_TIMEOUT_SEC
    while manager.is_running(project_id):
        assert time.monotonic() < deadline
        time.sleep(_WAIT_POLL_SEC)


class FakeFFmpeg:
    """Stands in for ``FFmpegClient``: writes text files instead of video and records the calls.

    A "segment" holds the name of its source clip, and a "joined video" the content of its
    segments, so tests can read which clips a review video consists of.
    """

    def __init__(self) -> None:
        self.probes: dict[str, VideoProbeResult | Exception] = {}
        self.measured_durations: dict[str, float] = {}
        self.transcodes: list[tuple[str, ReviewSegmentLayout]] = []
        self.concat_lists: list[str] = []
        self.joined_durations: list[float] = []
        self.before_transcode: Callable[[threading.Event], None] = lambda _: None
        self.frames: list[np.ndarray | Exception | None] = []
        self.crops: list[dict[str, Any]] = []
        self.batches: list[dict[str, Any]] = []
        self.batch_result: list[np.ndarray] | Exception | None = None
        # Frames of the whole video at the requested rate; an error is raised in its place.
        self.sampled_frames: Iterable[np.ndarray | Exception] = ()
        self.samplings: list[dict[str, Any]] = []

    def probe(self, path: Path, cancel_event: threading.Event | None = None) -> VideoProbeResult:
        result = self.probes.get(path.name, video_probe())
        if isinstance(result, Exception):
            raise result
        return result

    def iter_sampled_frames(
        self,
        video_path: Path,
        sample_fps: float,
        frame_size: tuple[int, int],
        **options: Any,
    ) -> Iterator[np.ndarray]:
        self.samplings.append({"path": video_path, "fps": sample_fps, "size": frame_size} | options)
        for frame in self.sampled_frames:
            if isinstance(frame, Exception):
                raise frame
            yield frame

    def transcode_review_segment(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        layout: ReviewSegmentLayout,
        cancel_event: threading.Event,
    ) -> str:
        self.before_transcode(cancel_event)
        if cancel_event.is_set():
            raise FFmpegCancelledError("ffmpeg review segment cancelled")
        self.transcodes.append((video_path.name, layout))
        output_path.write_text(f"{video_path.name};", encoding="utf-8")
        return "libx264"

    def probe_video_duration(
        self, path: Path, cancel_event: threading.Event | None = None
    ) -> float:
        source_name = path.read_text(encoding="utf-8").rstrip(";")
        return self.measured_durations.get(source_name, 10.0)

    def concat_review_segments(
        self,
        list_path: Path,
        output_path: Path,
        duration_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        listing = list_path.read_text(encoding="ascii")
        self.concat_lists.append(listing)
        self.joined_durations.append(duration_sec)
        names = re.findall(r"^file '(.+)'$", listing, re.MULTILINE)
        joined = "".join((list_path.parent / name).read_text(encoding="utf-8") for name in names)
        output_path.write_text(joined, encoding="utf-8")
        return output_path

    def extract_cropped_frame_at(
        self,
        video_path: Path,
        time_sec: float,
        crop_rect: PixelRect,
        output_size: tuple[int, int] | None = None,
        **options: Any,
    ) -> np.ndarray | None:
        self.crops.append(
            {"path": video_path, "time": time_sec, "rect": crop_rect, "size": output_size} | options
        )
        if self.frames:
            frame = self.frames.pop(0)
            if isinstance(frame, Exception):
                raise frame
            return frame
        return _gray(*(output_size or crop_rect[2:]))

    def extract_cropped_frames(
        self, video_path: Path, times_sec: Sequence[float], crop_rect: PixelRect, **options: Any
    ) -> list[np.ndarray]:
        self.batches.append(
            {"path": video_path, "times": list(times_sec), "rect": crop_rect} | options
        )
        if isinstance(self.batch_result, Exception):
            raise self.batch_result
        if self.batch_result is not None:
            return self.batch_result
        return [_gray(*crop_rect[2:]) for _ in times_sec]


def _gray(width: int, height: int) -> np.ndarray:
    return np.full((height, width, 3), 90, dtype=np.uint8)


class OtherThread:
    """A request that arrives while the worker is busy, and may have to wait for it."""

    def __init__(self, request: Callable[[], object]) -> None:
        self.error: Exception | None = None
        self._request = request
        self._thread = threading.Thread(target=self._run)

    def start(self) -> None:
        self._thread.start()

    def is_waiting(self) -> bool:
        """Whether the request has no answer yet, even after a moment."""
        self._thread.join(0.05)
        return self._thread.is_alive()

    def finish(self) -> None:
        self._thread.join(_WAIT_TIMEOUT_SEC)
        assert not self._thread.is_alive(), "The request was never answered."

    def _run(self) -> None:
        try:
            self._request()
        except Exception as exc:
            self.error = exc


class TranscodeGate:
    """Holds every transcode until it is opened or the stitch is cancelled."""

    def __init__(self, ffmpeg: FakeFFmpeg) -> None:
        self.reached = threading.Event()
        self.opened = threading.Event()
        ffmpeg.before_transcode = self._wait

    def _wait(self, cancel_event: threading.Event) -> None:
        self.reached.set()
        deadline = time.monotonic() + _WAIT_TIMEOUT_SEC
        while not self.opened.is_set() and not cancel_event.wait(_WAIT_POLL_SEC):
            if time.monotonic() > deadline:
                raise AssertionError("The gate was never opened.")
