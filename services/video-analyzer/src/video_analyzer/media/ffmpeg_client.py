"""FFmpeg/FFprobe wrapper for inspection, Pass 1 chunks, Pass 2 windows and Studio video."""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import math
import re
import subprocess
import threading
import time
from collections.abc import Callable, Coroutine, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise
from pathlib import Path
from types import TracebackType
from typing import Any, BinaryIO

import cv2
import httpx
import numpy as np

from video_analyzer.config import Settings
from video_analyzer.schemas.request import VideoSource

logger = logging.getLogger(__name__)

DEFAULT_FFPROBE_TIMEOUT_SEC: float = 60.0
DEFAULT_FFMPEG_TIMEOUT_SEC: float = 600.0
DEFAULT_DOWNLOAD_READ_TIMEOUT_SEC: float = 10.0
DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_SEC: float = 300.0

LIBX264_ENCODER: str = "libx264"
# Hardware encoders are preferred in this order when FFMPEG_VIDEO_ENCODER=auto.
ENCODER_PRIORITY: tuple[str, ...] = ("h264_nvenc", "h264_qsv", "h264_amf", LIBX264_ENCODER)
HWACCEL_DISABLED: str = "none"
MIN_KEYFRAME_INTERVAL_SEC: int = 1
MAX_KEYFRAME_INTERVAL_SEC: int = 5
MIN_TAIL_FRACTION: float = 0.5
PASS1_MEZZANINE_FILENAME: str = "pass1_mezzanine.mp4"
# Default mezzanine frame rate. Pass 1 chunks carry it as ``VideoChunk.fps``, so Gemini samples them
# at the mezzanine rate instead of its 1 fps default; verification clips keep the same 4 real fps.
DEFAULT_MEZZANINE_FPS: float = 4.0
VERIFICATION_CLIP_PRESET: str = "ultrafast"
VERIFICATION_CLIP_CRF: str = "28"
NATIVE_JPEG_QUALITY: int = 95
_ENCODER_PROBE_TIMEOUT_SEC: float = 30.0
_STREAM_POLL_INTERVAL_SEC: float = 0.1
_STREAM_EXIT_TIMEOUT_SEC: float = 5.0
_STDERR_TAIL_CHARS: int = 600
_PROCESS_STOP_TIMEOUT_SEC: float = 2.0
# The mezzanine decodes the whole source, so its timeout grows with the source duration:
# ``ffmpeg_timeout_sec`` plus this many seconds of budget per second of source video.
MEZZANINE_TIMEOUT_PER_SOURCE_SEC: float = 1.0
_KEYFRAME_EPSILON_SEC: float = 1e-3
_QUARTER_TURN_DEGREES: int = 90
_FULL_TURN_DEGREES: int = 360
_ENCODER_LINE_PATTERN = re.compile(r"^\s*V\S*\s+(\S+)")
# `ffmpeg -filters` lines: two or three flag characters, the filter name, then its pads ("V->V").
_FILTER_LINE_PATTERN = re.compile(r"^\s*\S{2,3}\s+(\S+)\s+\S+->\S+")
_DOWNLOAD_CANCELLED_MESSAGE = "Source video download cancelled."
_MOVFLAGS_FASTSTART = "+faststart"
_DOWNLOAD_CONNECT_TIMEOUT_CAP_SEC: float = 10.0


# Constant-quality arguments of the Pass 1 mezzanine, roughly equivalent to libx264 CRF 28.
_ENCODER_QUALITY_ARGS: dict[str, list[str]] = {
    LIBX264_ENCODER: ["-preset", "veryfast", "-crf", "28"],
    "h264_nvenc": ["-preset", "p4", "-rc", "vbr", "-cq", "28", "-b:v", "0"],
    "h264_qsv": ["-preset", "veryfast", "-global_quality", "28"],
    "h264_amf": ["-quality", "speed", "-rc", "cqp", "-qp_i", "28", "-qp_p", "28"],
}

# Per-encoder flags that turn every ``-force_key_frames`` keyframe into an IDR frame. Without them
# some hardware encoders (notably QSV) emit forced keyframes as non-IDR I-frames, which the MP4
# muxer does not mark as sync samples, so ``-c copy`` chunks start far before their window.
_ENCODER_FORCED_IDR_ARGS: dict[str, list[str]] = {
    "h264_nvenc": ["-forced-idr", "1"],
    "h264_qsv": ["-forced_idr", "1"],
    "h264_amf": ["-forced_idr", "1"],
    LIBX264_ENCODER: ["-forced-idr", "1"],
}

# A ``-c copy`` chunk may run longer than its nominal window by at most this much (keyframe
# snapping) before it is re-cut accurately from the mezzanine.
CHUNK_START_TOLERANCE_SEC: float = 1.0
MIN_CUT_DURATION_SEC: float = 0.5
_CHUNK_RECUT_STAGE = "ffmpeg pass1 chunk re-cut"
_VERIFICATION_CLIP_STAGE = "ffmpeg verification clip"

# Match Studio review video: dense keyframes make seeking in a browser immediate.
REVIEW_KEYFRAME_INTERVAL_SEC: int = 2
REVIEW_AUDIO_SAMPLE_RATE: int = 48000
# Sparkling pool water cost Quick Sync over 50 Mbit/s at constant quality, about 21 GB per match.
# With this ceiling the same footage took 6.5 Mbit/s and still looked clean.
DEFAULT_REVIEW_MAX_BITRATE_MBPS: int = 8
_REVIEW_QUALITY: str = "23"
_REVIEW_TARGET_SHARE: float = 0.75
_REVIEW_BUFFER_SHARE: float = 1.5
# Decoding 4K 10-bit HEVC and encoding in software can run several times slower than real time, and
# joining a full match copies up to tens of gigabytes, possibly on a slow external drive.
REVIEW_TIMEOUT_PER_SOURCE_SEC: float = 10.0
# Transfer characteristics of HDR sources: HLG (iPhone) and PQ (HDR10).
HDR_COLOR_TRANSFERS: frozenset[str] = frozenset({"arib-std-b67", "smpte2084"})
HDR_TO_SDR_FILTER: str = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
    "zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)
_HDR_TO_SDR_REQUIRED_FILTERS: frozenset[str] = frozenset({"zscale", "tonemap"})
_FILTER_PROBE_TIMEOUT_SEC: float = 30.0
# A caller waits for a native crop, so a hanging drive must not block it for minutes.
NATIVE_CROP_TIMEOUT_SEC: float = 60.0
# How far after the last wanted frame a batch still looks for it.
_BATCH_TAIL_SEC: float = 0.5
_BT709_OUTPUT_ARGS: tuple[str, ...] = (
    "-colorspace",
    "bt709",
    "-color_primaries",
    "bt709",
    "-color_trc",
    "bt709",
)
# The output options above do not replace tags that arrive with the frames; this filter does.
_BT709_TAGS_FILTER = "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
# Starts the audio at zero and fills gaps with silence.
_REVIEW_AUDIO_FILTER = "aresample=async=1:first_pts=0"
# The audio of a segment is cut or padded to end this long after the video; ``-shortest`` then
# removes the rest, so nothing drifts after the concatenation. ``-shortest`` alone is not enough:
# FFmpeg buffers only a few seconds for it, and while a 4K source is decoded slowly, a minute of
# longer audio or endless silence would get through.
_REVIEW_AUDIO_MARGIN_SEC: float = 1.0
_REVIEW_SILENCE_SOURCE = f"anullsrc=channel_layout=mono:sample_rate={REVIEW_AUDIO_SAMPLE_RATE}"

# Ends the output after this many video frames.
_FRAME_COUNT_OPTION: str = "-frames:v"
# Writes decoded frames as uncompressed BGR pixels to the standard output.
_RAW_BGR_OUTPUT_ARGS: tuple[str, ...] = ("-f", "rawvideo", "-pix_fmt", "bgr24", "pipe:1")
# Chroma-subsampled video stores colors for blocks of 2x2 pixels.
MIN_FRAME_SIZE = 2

PixelRect = tuple[int, int, int, int]
"""``(x, y, width, height)`` in pixels."""


def _review_rate_args(max_mbps: int) -> dict[str, list[str]]:
    """Return the per-encoder arguments that keep a review video below ``max_mbps``.

    libx264 and NVENC encode at constant quality until they reach the ceiling. Quick Sync and AMF
    aim at three quarters of it instead, because their constant-quality modes ignore a ceiling.
    """
    target = max(1, round(max_mbps * _REVIEW_TARGET_SHARE))
    target_args = ["-b:v", f"{target}M"]
    wide_ceiling = ["-maxrate", f"{max_mbps}M", "-bufsize", f"{max_mbps * 2}M"]
    buffer = max(target, round(max_mbps * _REVIEW_BUFFER_SHARE))
    ceiling = ["-maxrate", f"{max_mbps}M", "-bufsize", f"{buffer}M"]
    nvenc_quality = ["-rc", "vbr", "-cq", _REVIEW_QUALITY]
    return {
        LIBX264_ENCODER: ["-preset", "veryfast", "-crf", _REVIEW_QUALITY, *wide_ceiling],
        "h264_nvenc": ["-preset", "p4", *nvenc_quality, *target_args, *wide_ceiling],
        "h264_qsv": ["-preset", "veryfast", *target_args, *ceiling],
        "h264_amf": ["-quality", "speed", "-rc", "vbr_peak", *target_args, *ceiling],
    }


def is_hdr_transfer(color_transfer: str | None) -> bool:
    """Return whether ffprobe's ``color_transfer`` marks an HDR (HLG or PQ) source."""
    return color_transfer in HDR_COLOR_TRANSFERS


class FFmpegCancelledError(RuntimeError):
    """Raised when a media download or FFmpeg/FFprobe subprocess is cancelled cooperatively."""


@dataclass(frozen=True, slots=True)
class VideoProbeResult:
    """Technical metadata extracted via ffprobe.

    ``width``/``height`` are the *display* dimensions: they already account for a 90/270 degree
    rotation (``rotation_deg``), because FFmpeg auto-rotates the frames it emits. The stream
    index identifies the video stream that ``probe`` selected so FFmpeg passes map it explicitly.
    ``duration_sec`` covers the whole file; ``video_duration_sec`` is the length of the video stream
    alone, when the container reports it. ``color_transfer`` is ``None`` when the source does not
    tag it.
    """

    duration_sec: float
    width: int
    height: int
    fps: float
    has_audio: bool
    codec_name: str
    video_stream_index: int | None = None
    rotation_deg: int = 0
    color_transfer: str | None = None
    video_duration_sec: float | None = None


@dataclass(frozen=True, slots=True)
class ReviewSegmentLayout:
    """Uniform format of the review-video segments and the place of one clip on the canvas.

    Every segment of a review video shares the canvas, the frame rate and the presence of audio;
    only ``content_rect`` differs, for clips that need black bars.
    """

    canvas_width: int
    canvas_height: int
    fps: float
    content_rect: PixelRect
    has_audio: bool

    @property
    def fills_canvas(self) -> bool:
        """Whether the clip covers the whole canvas, without black bars."""
        return self.content_rect == (0, 0, self.canvas_width, self.canvas_height)


@dataclass(frozen=True, slots=True)
class VideoChunk:
    """A compressed, downscaled Pass 1 video chunk with timeline offsets.

    ``fps`` is the real frame rate of the chunk, at which Gemini should sample it; ``None`` when it
    is unknown.
    """

    index: int
    start_sec: float
    end_sec: float
    path: Path
    fps: float | None = None


@dataclass(slots=True)
class ExtractedFrame:
    """A Pass 2 frame: a detection-resolution image plus an optional compact native copy.

    ``image_bgr`` is what detectors and the tracker see. When the source was downscaled for
    detection, the original native pixels are kept only as JPEG bytes (``native_jpeg``) and are
    decoded on demand by :meth:`native_bgr`, which keeps per-window memory far below that of
    holding raw 4K frames. Without a native copy, ``image_bgr`` already is the native frame.
    """

    index: int
    video_time_sec: float
    image_bgr: np.ndarray
    native_width: int = 0
    native_height: int = 0
    native_jpeg: bytes | None = None

    def __post_init__(self) -> None:
        height, width = self.image_bgr.shape[:2]
        if self.native_width <= 0:
            self.native_width = width
        if self.native_height <= 0:
            self.native_height = height

    @property
    def scale_x(self) -> float:
        """Horizontal factor mapping detection-image pixels to native pixels."""
        return self.native_width / float(self.image_bgr.shape[1])

    @property
    def scale_y(self) -> float:
        """Vertical factor mapping detection-image pixels to native pixels."""
        return self.native_height / float(self.image_bgr.shape[0])

    def native_bgr(self) -> np.ndarray:
        """Return the native-resolution BGR frame, decoding the compact copy when present."""
        if self.native_jpeg is None:
            return self.image_bgr
        decoded = cv2.imdecode(np.frombuffer(self.native_jpeg, dtype=np.uint8), cv2.IMREAD_COLOR)
        if decoded is None:
            raise RuntimeError(f"Failed to decode native copy of Pass 2 frame {self.index}.")
        return decoded


def _require_even_rect(rect: PixelRect) -> None:
    """Raise ``ValueError`` for a region that FFmpeg would round or cannot cut out."""
    x, y, width, height = rect
    is_too_small = min(width, height) < MIN_FRAME_SIZE
    if is_too_small or min(x, y) < 0 or any(value % 2 for value in rect):
        raise ValueError("crop_rect needs even, non-negative values and at least 2x2 pixels.")


def _first_frames_filter(times_sec: Sequence[float]) -> str:
    """Return the FFmpeg filter that keeps the first frame at or after each time."""
    # ``prev_t`` is NaN for the very first frame, and comparisons with NaN are false.
    picks = (f"gte(t,{t:.4f})*not(gte(prev_t,{t:.4f}))" for t in times_sec)
    return f"select='{'+'.join(picks)}'"


def compute_keyframe_interval(chunk_duration_sec: int, overlap_sec: int) -> int:
    """Return the largest keyframe interval (1-5 s) that evenly divides every chunk boundary.

    The interval divides the chunk duration, the overlap, and therefore the chunk step, so each
    overlapping chunk starts and ends on a keyframe and can be cut with ``-c copy`` cleanly.
    """
    common = math.gcd(max(1, int(chunk_duration_sec)), max(0, int(overlap_sec)))
    for candidate in range(MAX_KEYFRAME_INTERVAL_SEC, MIN_KEYFRAME_INTERVAL_SEC - 1, -1):
        if common % candidate == 0:
            return candidate
    return MIN_KEYFRAME_INTERVAL_SEC


class _RawFrameStream:
    """Context manager reading fixed-size raw frames from an ffmpeg stdout pipe.

    A watchdog thread terminates the process on cancellation or timeout so blocking reads
    return promptly. stderr is drained concurrently so ffmpeg can never block on a full pipe.
    """

    def __init__(
        self,
        cmd: list[str],
        frame_bytes: int,
        stage_name: str,
        timeout_sec: float,
        cancel_event: threading.Event | None,
    ) -> None:
        self._cmd = cmd
        self._frame_bytes = frame_bytes
        self._stage_name = stage_name
        self._timeout_sec = timeout_sec
        self._cancel_event = cancel_event
        self._proc: subprocess.Popen[bytes] | None = None
        self._stop = threading.Event()
        self._abort_reason: str | None = None
        self._stderr_tail = ""
        self._threads: list[threading.Thread] = []
        # One buffer reused for every frame: avoids allocating (and joining) 25 MB per 4K frame.
        self._buffer = bytearray(frame_bytes)

    def __enter__(self) -> _RawFrameStream:
        if self._cancel_event is not None and self._cancel_event.is_set():
            raise FFmpegCancelledError(f"{self._stage_name} cancelled before subprocess start.")
        try:
            self._proc = subprocess.Popen(
                self._cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Required binary '{self._cmd[0]}' for {self._stage_name} was not found on PATH."
            ) from exc
        deadline = time.monotonic() + self._timeout_sec
        for target, args in (
            (self._drain_stderr, ()),
            (self._watch, (deadline,)),
        ):
            thread = threading.Thread(target=target, args=args, daemon=True)
            thread.start()
            self._threads.append(thread)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            self._stop_process(proc)
            for stream in (proc.stdout, proc.stderr):
                self._close_quietly(stream)
        for thread in self._threads:
            thread.join(timeout=2.0)

    def read_frame(self) -> bytearray | None:
        """Read exactly one frame into the shared buffer and return it.

        Returns None at end of stream (a partial trailing frame is dropped). The returned buffer
        is overwritten by the next call, so callers must copy or consume it immediately.
        """
        assert self._proc is not None and self._proc.stdout is not None
        view = memoryview(self._buffer)
        filled = 0
        while filled < self._frame_bytes:
            read = self._proc.stdout.readinto(view[filled:])
            if not read:
                return None
            filled += read
        return self._buffer

    def finish(self) -> None:
        """Validate how the process ended; raise for cancellation, timeout, or non-zero exit."""
        assert self._proc is not None
        try:
            self._proc.wait(timeout=_STREAM_EXIT_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            self._stop_process(self._proc)
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2.0)
        if self._abort_reason == "cancelled":
            raise FFmpegCancelledError(f"{self._stage_name} cancelled while running.")
        if self._abort_reason == "timeout":
            raise TimeoutError(f"{self._stage_name} timed out after {self._timeout_sec:.1f}s.")
        if self._proc.returncode != 0:
            raise RuntimeError(
                f"{self._stage_name} failed (exit {self._proc.returncode}): {self._stderr_tail}"
            )

    def _drain_stderr(self) -> None:
        assert self._proc is not None
        try:
            raw = self._proc.stderr.read() if self._proc.stderr is not None else b""
        except (OSError, ValueError):
            return
        self._stderr_tail = raw.decode("utf-8", errors="replace").strip()[-_STDERR_TAIL_CHARS:]

    def _watch(self, deadline: float) -> None:
        assert self._proc is not None
        while not self._stop.wait(_STREAM_POLL_INTERVAL_SEC):
            if self._cancel_event is not None and self._cancel_event.is_set():
                self._abort_reason = "cancelled"
            elif time.monotonic() > deadline:
                self._abort_reason = "timeout"
            else:
                continue
            self._stop_process(self._proc)
            return

    @staticmethod
    def _stop_process(proc: subprocess.Popen[bytes]) -> None:
        """Terminate, wait (bounded), then kill, without touching the stdout/stderr pipes.

        ``communicate()`` must not be used here: another thread may be inside ``readinto`` on
        stdout or draining stderr, and pipe closure is left to :meth:`__exit__`.
        """
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=_PROCESS_STOP_TIMEOUT_SEC)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=_PROCESS_STOP_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass

    @staticmethod
    def _close_quietly(stream: BinaryIO | None) -> None:
        if stream is None:
            return
        try:
            stream.close()
        except (OSError, ValueError):
            pass


class FFmpegClient:
    """Cross-platform (Windows/Linux) FFmpeg and FFprobe media processor."""

    def __init__(
        self,
        ffmpeg_bin: str = "ffmpeg",
        ffprobe_bin: str = "ffprobe",
        ffprobe_timeout_sec: float = DEFAULT_FFPROBE_TIMEOUT_SEC,
        ffmpeg_timeout_sec: float = DEFAULT_FFMPEG_TIMEOUT_SEC,
        download_read_timeout_sec: float = DEFAULT_DOWNLOAD_READ_TIMEOUT_SEC,
        download_total_timeout_sec: float = DEFAULT_DOWNLOAD_TOTAL_TIMEOUT_SEC,
        http_client: httpx.AsyncClient | None = None,
        hwaccel: str = "auto",
        video_encoder: str = "auto",
        extraction_threads: int = 0,
        extraction_hwaccel: str | None = None,
        review_max_bitrate_mbps: int = DEFAULT_REVIEW_MAX_BITRATE_MBPS,
    ) -> None:
        if ffprobe_timeout_sec <= 0:
            raise ValueError("ffprobe_timeout_sec must be positive.")
        if ffmpeg_timeout_sec <= 0:
            raise ValueError("ffmpeg_timeout_sec must be positive.")
        if download_read_timeout_sec <= 0:
            raise ValueError("download_read_timeout_sec must be positive.")
        if download_total_timeout_sec <= 0:
            raise ValueError("download_total_timeout_sec must be positive.")
        if http_client is not None and not isinstance(http_client, httpx.AsyncClient):
            raise TypeError(
                "http_client must be an httpx.AsyncClient or None; "
                "synchronous clients cannot interrupt slow response headers."
            )
        self._ffmpeg_bin = ffmpeg_bin
        self._ffprobe_bin = ffprobe_bin
        self._ffprobe_timeout_sec = ffprobe_timeout_sec
        self._ffmpeg_timeout_sec = ffmpeg_timeout_sec
        self._download_read_timeout_sec = download_read_timeout_sec
        self._download_total_timeout_sec = download_total_timeout_sec
        self._http_client = http_client
        self._hwaccel = (hwaccel or "auto").strip().lower()
        self._video_encoder_setting = (video_encoder or "auto").strip().lower()
        # 0 keeps ffmpeg's default decoder threading; a small cap shrinks the 4K decoder's RAM.
        self._extraction_threads = max(0, int(extraction_threads))
        # Pass 2 decoders default to the Pass 1 setting; hardware surface pools can multiply the
        # per-decoder RAM of 4K HEVC, so deployments usually set this to "none".
        self._extraction_hwaccel = (
            self._hwaccel
            if extraction_hwaccel is None
            else (extraction_hwaccel.strip().lower() or "auto")
        )
        self._review_rate_args = _review_rate_args(review_max_bitrate_mbps)
        self._encoder_candidates: list[str] | None = None
        self._encoder_lock = threading.Lock()
        self._hdr_tone_mapping: bool | None = None
        self._filter_lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings) -> FFmpegClient:
        """Build a client with the FFmpeg binaries, encoder and decoder options of the service."""
        return cls(
            ffmpeg_bin=settings.ffmpeg_bin,
            ffprobe_bin=settings.ffprobe_bin,
            hwaccel=settings.ffmpeg_hwaccel,
            video_encoder=settings.ffmpeg_video_encoder,
            extraction_threads=settings.ffmpeg_extraction_threads,
            extraction_hwaccel=settings.ffmpeg_extraction_hwaccel,
            review_max_bitrate_mbps=settings.studio_review_max_bitrate_mbps,
        )

    def resolve_source_path(
        self,
        source: VideoSource,
        work_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Resolve a local path or download a presigned URL once into the working directory."""
        self._check_download_cancelled(cancel_event)
        if source.kind == "local_path":
            assert source.local_path is not None
            path = Path(source.local_path)
            if not path.is_file():
                raise FileNotFoundError(f"Video file not found: {path}")
            return path

        assert source.uri is not None
        dest_path = work_dir / "source_video.mp4"
        return self._download_source_video(source.uri, dest_path, cancel_event)

    def _download_source_video(
        self,
        uri: str,
        dest_path: Path,
        cancel_event: threading.Event | None,
    ) -> Path:
        deadline = time.monotonic() + self._download_total_timeout_sec
        logger.info("Downloading source video from presigned URI to %s.", dest_path)

        try:
            # The file is opened and closed here, outside the event loop. asyncio.run() waits for
            # in-flight writer threads, so the handle is closed before any cleanup unlinks it.
            with dest_path.open("wb") as handle:
                self._run_coro(
                    self._download_source_video_async(uri, handle, deadline, cancel_event)
                )
        except httpx.HTTPStatusError as exc:
            dest_path.unlink(missing_ok=True)
            status_code = exc.response.status_code
            raise RuntimeError(f"Failed to download source video (HTTP {status_code}).") from None
        except httpx.TimeoutException:
            dest_path.unlink(missing_ok=True)
            if cancel_event is not None and cancel_event.is_set():
                raise FFmpegCancelledError(_DOWNLOAD_CANCELLED_MESSAGE) from None
            raise TimeoutError("Source video download timed out while reading response.") from None
        except httpx.HTTPError as exc:
            dest_path.unlink(missing_ok=True)
            raise RuntimeError(f"Failed to download source video ({type(exc).__name__}).") from None
        except BaseException:
            dest_path.unlink(missing_ok=True)
            raise
        return dest_path

    def _build_download_http_timeout(self) -> httpx.Timeout:
        """Build per-operation httpx timeouts bounded by the total download budget."""
        per_op_timeout = min(self._download_read_timeout_sec, self._download_total_timeout_sec)
        connect_timeout = min(per_op_timeout, _DOWNLOAD_CONNECT_TIMEOUT_CAP_SEC)
        return httpx.Timeout(
            connect=connect_timeout,
            read=per_op_timeout,
            write=connect_timeout,
            pool=connect_timeout,
        )

    async def _download_source_video_async(
        self,
        uri: str,
        handle: BinaryIO,
        deadline: float,
        cancel_event: threading.Event | None,
        poll_interval_sec: float = 0.05,
    ) -> None:
        http_timeout = self._build_download_http_timeout()

        async def _stream_download() -> None:
            if isinstance(self._http_client, httpx.AsyncClient):
                async with self._http_client.stream(
                    "GET",
                    uri,
                    follow_redirects=True,
                    timeout=http_timeout,
                ) as response:
                    await self._consume_async_response(response, handle, deadline, cancel_event)
                return

            async with (
                httpx.AsyncClient(follow_redirects=True, timeout=http_timeout) as client,
                client.stream("GET", uri) as response,
            ):
                await self._consume_async_response(response, handle, deadline, cancel_event)

        download_task = asyncio.create_task(_stream_download())
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                await self._await_download_task(download_task, cancel_event, poll_interval_sec)
        except TimeoutError:
            raise TimeoutError(self._download_deadline_message()) from None
        except BaseException:
            if not download_task.done():
                download_task.cancel()
                await asyncio.gather(download_task, return_exceptions=True)
            raise

    @staticmethod
    async def _await_download_task(
        download_task: asyncio.Task[None],
        cancel_event: threading.Event | None,
        poll_interval_sec: float,
    ) -> None:
        """Wait for the download task, cancelling it as soon as ``cancel_event`` is set."""
        poll_slice = poll_interval_sec if cancel_event is not None else None
        while not download_task.done():
            if cancel_event is not None and cancel_event.is_set():
                download_task.cancel()
                await asyncio.gather(download_task, return_exceptions=True)
                raise FFmpegCancelledError(_DOWNLOAD_CANCELLED_MESSAGE)
            await asyncio.wait({download_task}, timeout=poll_slice)
        await download_task

    def _download_deadline_message(self) -> str:
        return (
            "Source video download exceeded total timeout "
            f"of {self._download_total_timeout_sec:.1f}s."
        )

    async def _consume_async_response(
        self,
        response: httpx.Response,
        handle: BinaryIO,
        deadline: float,
        cancel_event: threading.Event | None,
    ) -> None:
        self._check_download_cancelled(cancel_event)
        response.raise_for_status()
        async for chunk in response.aiter_bytes():
            self._check_download_cancelled(cancel_event)
            if time.monotonic() > deadline:
                raise TimeoutError(self._download_deadline_message())
            # Disk writes run in a worker thread so they never block the event loop.
            await asyncio.to_thread(handle.write, chunk)
            self._check_download_cancelled(cancel_event)
        self._check_download_cancelled(cancel_event)

    @staticmethod
    def _run_coro(coro: Coroutine[Any, Any, None]) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run(coro)
            return
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, coro).result()

    @staticmethod
    def _check_download_cancelled(cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise FFmpegCancelledError(_DOWNLOAD_CANCELLED_MESSAGE)

    def probe(
        self,
        video_path: Path,
        cancel_event: threading.Event | None = None,
    ) -> VideoProbeResult:
        """Inspect video resolution, frame rate, duration, and audio presence using ffprobe."""
        cmd = [
            self._ffprobe_bin,
            "-v",
            "quiet",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(video_path),
        ]
        completed = self._run_command(
            cmd,
            "ffprobe",
            timeout_sec=self._ffprobe_timeout_sec,
            cancel_event=cancel_event,
        )
        payload: dict[str, Any] = json.loads(completed.stdout or "{}")
        streams = payload.get("streams", [])
        fmt = payload.get("format", {})

        video_stream = self._select_video_stream(streams)
        if video_stream is None:
            raise RuntimeError(f"No video stream found in '{video_path}'.")

        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        width = int(video_stream.get("width", 0))
        height = int(video_stream.get("height", 0))
        rotation_deg = self._parse_rotation(video_stream)
        if rotation_deg in (_QUARTER_TURN_DEGREES, _FULL_TURN_DEGREES - _QUARTER_TURN_DEGREES):
            # FFmpeg auto-rotates, so the frames it emits have swapped dimensions.
            width, height = height, width
        codec_name = str(video_stream.get("codec_name", "unknown"))
        fps = self._parse_frame_rate(
            video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or "30/1"
        )
        duration_sec = self._parse_duration(video_stream, fmt)
        stream_index = video_stream.get("index")

        return VideoProbeResult(
            duration_sec=duration_sec,
            width=width,
            height=height,
            fps=fps,
            has_audio=has_audio,
            codec_name=codec_name,
            video_stream_index=stream_index if isinstance(stream_index, int) else None,
            rotation_deg=rotation_deg,
            color_transfer=video_stream.get("color_transfer"),
            video_duration_sec=self._positive_seconds(video_stream.get("duration")),
        )

    @staticmethod
    def _select_video_stream(streams: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Pick the first real video stream, skipping attached cover art when possible."""
        videos = [s for s in streams if s.get("codec_type") == "video"]
        real = [s for s in videos if not (s.get("disposition") or {}).get("attached_pic")]
        return (real or videos or [None])[0]

    @staticmethod
    def _parse_rotation(video_stream: dict[str, Any]) -> int:
        """Return the display rotation in degrees normalized to 0, 90, 180 or 270.

        Reads the display-matrix side data (``rotation``) and the legacy ``rotate`` tag. Only the
        axis swap of quarter turns matters to callers, so the rotation sense is not preserved.
        """
        raw: Any = (video_stream.get("tags") or {}).get("rotate")
        for side_data in video_stream.get("side_data_list") or []:
            if "rotation" in side_data:
                raw = side_data["rotation"]
        try:
            degrees = round(float(raw))
        except (TypeError, ValueError):
            return 0
        return degrees % _FULL_TURN_DEGREES

    def create_pass1_chunks(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_dir: Path,
        chunk_duration_sec: int = 120,
        overlap_sec: int = 15,
        target_height: int = 720,
        mezzanine_fps: float = DEFAULT_MEZZANINE_FPS,
        cancel_event: threading.Event | None = None,
        timings: dict[str, float] | None = None,
    ) -> list[VideoChunk]:
        """Build overlapping Pass 1 chunks from a single one-pass 720p mezzanine transcode.

        The source (often 4K) is decoded exactly once into a keyframe-aligned mezzanine; each
        chunk is then cut with ``-c copy``, so no chunk re-decodes the 4K source. The mezzanine
        stays on disk at :meth:`mezzanine_path` so the verifier can cut accurate clips from it.

        Args:
            mezzanine_fps: Frame rate of the mezzanine; every returned chunk carries it as
                ``VideoChunk.fps`` so Pass 1 is sampled at the same rate.
            timings: Optional dict that receives ``pass1Mezzanine`` and ``pass1ChunkSlicing``
                elapsed seconds.
        """
        if target_height < 2:
            raise ValueError("target_height must be at least 2 pixels for yuv420p encoding.")
        output_dir.mkdir(parents=True, exist_ok=True)
        keyframe_interval = compute_keyframe_interval(chunk_duration_sec, overlap_sec)
        windows = self.compute_chunk_windows(
            total_duration_sec=probe.duration_sec,
            chunk_duration_sec=chunk_duration_sec,
            overlap_sec=overlap_sec,
        )

        t_mezzanine = time.monotonic()
        mezzanine_path, encoder = self._create_mezzanine_with_encoder(
            video_path=video_path,
            probe=probe,
            output_path=self.mezzanine_path(output_dir),
            target_height=target_height,
            fps=mezzanine_fps,
            keyframe_interval_sec=keyframe_interval,
            cancel_event=cancel_event,
        )
        t_slicing = time.monotonic()
        chunks, recut_count = self._slice_chunks_counting_recuts(
            mezzanine_path, windows, output_dir, cancel_event, fps=mezzanine_fps
        )
        if recut_count:
            self._evict_drifting_encoder(encoder, recut_count)
        if timings is not None:
            timings["pass1Mezzanine"] = round(t_slicing - t_mezzanine, 3)
            timings["pass1ChunkSlicing"] = round(time.monotonic() - t_slicing, 3)
        return chunks

    @staticmethod
    def mezzanine_path(output_dir: Path) -> Path:
        """Return where :meth:`create_pass1_chunks` writes the mezzanine inside ``output_dir``."""
        return output_dir / PASS1_MEZZANINE_FILENAME

    def create_mezzanine(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        target_height: int,
        fps: float,
        keyframe_interval_sec: int,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Transcode the source once into a downscaled H.264 mezzanine with regular keyframes.

        Uses hardware decode (``-hwaccel``) and walks the encoder priority list
        (``h264_nvenc`` -> ``h264_qsv`` -> ``h264_amf`` -> ``libx264``): an encoder that fails at
        runtime is tried past and the next candidate is used, with ``libx264`` as the final
        fallback. Failed encoders are dropped (for the life of this client) only once a later
        candidate succeeds; if every candidate fails (e.g. a corrupted source), the cached
        candidates are left unchanged and the last error is re-raised.

        ``fps`` is applied before ``scale`` so a 30/60 fps 4K source is decimated to the
        mezzanine rate first; scaling every 4K frame only to discard most of them is ~4x slower.

        Returns:
            ``output_path``, once the mezzanine has been written.
        """
        mezzanine_path, _ = self._create_mezzanine_with_encoder(
            video_path=video_path,
            probe=probe,
            output_path=output_path,
            target_height=target_height,
            fps=fps,
            keyframe_interval_sec=keyframe_interval_sec,
            cancel_event=cancel_event,
        )
        return mezzanine_path

    def _create_mezzanine_with_encoder(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        target_height: int,
        fps: float,
        keyframe_interval_sec: int,
        cancel_event: threading.Event | None = None,
    ) -> tuple[Path, str]:
        """Build the mezzanine (see :meth:`create_mezzanine`) and return it with its encoder."""

        def build_command(encoder: str) -> list[str]:
            return self._build_mezzanine_command(
                video_path, probe, output_path, encoder, target_height, fps, keyframe_interval_sec
            )

        encoder, elapsed_sec = self._encode_with_fallback(
            build_command,
            "ffmpeg pass1 mezzanine",
            self._mezzanine_timeout_sec(probe),
            cancel_event,
        )
        logger.info(
            "Pass 1 mezzanine built with video encoder '%s' in %.1fs.", encoder, elapsed_sec
        )
        return output_path, encoder

    def _encode_with_fallback(
        self,
        build_command: Callable[[str], list[str]],
        stage_name: str,
        timeout_sec: float,
        cancel_event: threading.Event | None,
    ) -> tuple[str, float]:
        """Run an encode with the first working encoder; return its name and elapsed seconds.

        Failed encoders are discarded only once a later candidate succeeds, so a broken source
        leaves the cached candidates unchanged. If every candidate fails, the last error is raised.
        """
        last_error: RuntimeError | None = None
        failed_encoders: list[str] = []
        for encoder in self._video_encoder_candidates(cancel_event):
            started = time.monotonic()
            try:
                self._run_command(
                    build_command(encoder),
                    stage_name,
                    timeout_sec=timeout_sec,
                    cancel_event=cancel_event,
                )
            except FFmpegCancelledError:
                raise
            except RuntimeError as exc:
                last_error = exc
                if encoder == LIBX264_ENCODER:
                    break
                logger.warning("Video encoder '%s' failed (%s); trying the next.", encoder, exc)
                failed_encoders.append(encoder)
                continue
            for failed_encoder in failed_encoders:
                self._discard_video_encoder(failed_encoder)
            return encoder, time.monotonic() - started
        assert last_error is not None
        raise last_error

    def _evict_drifting_encoder(self, encoder: str, recut_count: int) -> None:
        """Stop using ``encoder`` for future jobs after its mezzanine forced chunk re-cuts.

        ``libx264`` is the final fallback and is never discarded; its re-cuts are only logged.
        """
        if encoder == LIBX264_ENCODER:
            logger.warning(
                "%d Pass 1 chunk(s) needed an accurate re-cut with encoder '%s'.",
                recut_count,
                encoder,
            )
            return
        logger.warning(
            "Video encoder '%s' produced a mezzanine whose stream-copy chunks overran their "
            "windows (%d re-cut); it is discarded for future jobs on this client.",
            encoder,
            recut_count,
        )
        self._discard_video_encoder(encoder)

    def slice_chunks(
        self,
        mezzanine_path: Path,
        windows: list[tuple[float, float]],
        output_dir: Path,
        cancel_event: threading.Event | None = None,
    ) -> list[VideoChunk]:
        """Cut overlapping chunks from the mezzanine with ``-c copy`` (no re-encode).

        A stream-copy cut can only begin on a keyframe. Each window start is therefore snapped
        back to the nearest keyframe at or before it (read from the mezzanine), and the returned
        ``VideoChunk.start_sec`` is that real first-packet time, so timeline offsets stay exact
        for any ``pass1Fps`` even when forced keyframes do not land on the nominal grid.

        After each cut the chunk's real video duration is probed. When it exceeds the nominal
        window (``end - window start``) by more than :data:`CHUNK_START_TOLERANCE_SEC` (the
        mezzanine lacks usable keyframes near the window start), the chunk is re-cut accurately
        with a re-encode and its ``start_sec`` becomes the nominal window start.

        Returns:
            One :class:`VideoChunk` per window, in window order.
        """
        chunks, _ = self._slice_chunks_counting_recuts(
            mezzanine_path, windows, output_dir, cancel_event
        )
        return chunks

    def _slice_chunks_counting_recuts(
        self,
        mezzanine_path: Path,
        windows: list[tuple[float, float]],
        output_dir: Path,
        cancel_event: threading.Event | None,
        fps: float | None = None,
    ) -> tuple[list[VideoChunk], int]:
        """Implement :meth:`slice_chunks` and also return how many chunks were re-cut.

        ``fps`` is the mezzanine frame rate recorded on every chunk (``None``: unknown).
        """
        output_dir.mkdir(parents=True, exist_ok=True)
        keyframes = self._probe_keyframe_times(mezzanine_path, cancel_event)
        chunks: list[VideoChunk] = []
        recut_count = 0
        for idx, (window_start_sec, end_sec) in enumerate(windows):
            chunk_path = output_dir / f"pass1_chunk_{idx:04d}.mp4"
            start_sec = self._snap_to_keyframe(window_start_sec, keyframes)
            self._copy_cut(mezzanine_path, start_sec, end_sec, chunk_path, cancel_event)
            nominal_sec = max(MIN_CUT_DURATION_SEC, end_sec - window_start_sec)
            if self._chunk_overruns(idx, chunk_path, nominal_sec, cancel_event):
                self._cut_accurate(
                    mezzanine_path,
                    window_start_sec,
                    nominal_sec,
                    chunk_path,
                    cancel_event=cancel_event,
                    stage_name=_CHUNK_RECUT_STAGE,
                )
                start_sec = window_start_sec
                recut_count += 1
            chunks.append(
                VideoChunk(
                    index=idx, start_sec=start_sec, end_sec=end_sec, path=chunk_path, fps=fps
                )
            )
        return chunks, recut_count

    def _copy_cut(
        self,
        mezzanine_path: Path,
        start_sec: float,
        end_sec: float,
        out_path: Path,
        cancel_event: threading.Event | None,
    ) -> None:
        """Stream-copy ``[start_sec, end_sec]`` of the mezzanine into ``out_path``."""
        cmd = [
            self._ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-ss",
            f"{start_sec:.6f}",  # keyframe times carry 6 decimals; avoid rounding below one
            "-i",
            str(mezzanine_path),
            "-t",
            f"{max(MIN_CUT_DURATION_SEC, end_sec - start_sec):.3f}",
            "-map_metadata",
            "-1",
            "-c",
            "copy",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            _MOVFLAGS_FASTSTART,
            str(out_path),
        ]
        self._run_command(
            cmd,
            "ffmpeg pass1 chunk slicing",
            timeout_sec=self._ffmpeg_timeout_sec,
            cancel_event=cancel_event,
        )

    def _chunk_overruns(
        self,
        index: int,
        chunk_path: Path,
        nominal_sec: float,
        cancel_event: threading.Event | None,
    ) -> bool:
        """Return True (and warn) when a copied chunk runs past its window beyond tolerance."""
        actual_sec = self._probe_video_duration_sec(chunk_path, cancel_event)
        if actual_sec is None:
            return False
        drift_sec = actual_sec - nominal_sec
        if drift_sec <= CHUNK_START_TOLERANCE_SEC:
            return False
        logger.warning(
            "Pass 1 chunk %d is %.3fs longer than its %.3fs window after the stream-copy cut "
            "(mezzanine keyframes missing or not IDR); re-cutting it accurately.",
            index,
            drift_sec,
            nominal_sec,
        )
        return True

    def cut_verification_clip(
        self,
        mezzanine_path: Path,
        center_sec: float,
        pre_sec: float,
        post_sec: float,
        out_path: Path,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Cut an accurate ``[center - pre, center + post]`` clip from the mezzanine.

        The clip is re-encoded (``libx264 -preset ultrafast``) with an input-side ``-ss``: FFmpeg
        seeks to the nearest keyframe without decoding from 0:00 and then decodes up to the exact
        start, so the cut stays frame accurate while seeking stays fast. Audio is kept. The start is
        clamped at 0 s; the end is naturally clamped by the end of the mezzanine.
        """
        start_sec = max(0.0, center_sec - pre_sec)
        duration_sec = max(MIN_CUT_DURATION_SEC, center_sec + post_sec - start_sec)
        return self._cut_accurate(
            mezzanine_path, start_sec, duration_sec, out_path, cancel_event=cancel_event
        )

    def _cut_accurate(
        self,
        mezzanine_path: Path,
        start_sec: float,
        duration_sec: float,
        out_path: Path,
        *,
        cancel_event: threading.Event | None = None,
        stage_name: str = _VERIFICATION_CLIP_STAGE,
    ) -> Path:
        """Re-encode ``[start_sec, start_sec + duration_sec]`` of the mezzanine frame-accurately.

        Uses an input-side ``-ss`` with ``libx264 -preset ultrafast``; the first audio stream (if
        any) is kept as 16 kHz mono AAC, matching the mezzanine's audio layout.
        """
        out_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self._ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-ss",
            f"{start_sec:.3f}",
            "-i",
            str(mezzanine_path),
            "-t",
            f"{duration_sec:.3f}",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-map_metadata",
            "-1",
            "-c:v",
            LIBX264_ENCODER,
            "-preset",
            VERIFICATION_CLIP_PRESET,
            "-crf",
            VERIFICATION_CLIP_CRF,
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "32k",
            "-movflags",
            _MOVFLAGS_FASTSTART,
            str(out_path),
        ]
        self._run_command(
            cmd,
            stage_name,
            timeout_sec=self._ffmpeg_timeout_sec,
            cancel_event=cancel_event,
        )
        return out_path

    def _probe_video_duration_sec(
        self, video_path: Path, cancel_event: threading.Event | None
    ) -> float | None:
        """Return the first video stream's duration in seconds, or None (with a warning)."""
        try:
            return self.probe_video_duration(
                video_path, cancel_event, stage_name="ffprobe pass1 chunk duration"
            )
        except FFmpegCancelledError:
            raise
        except (RuntimeError, TimeoutError) as exc:
            logger.warning(
                "Duration probe of '%s' failed (%s); keeping the stream-copy cut.",
                video_path.name,
                exc,
            )
            return None

    def probe_video_duration(
        self,
        video_path: Path,
        cancel_event: threading.Event | None = None,
        *,
        stage_name: str = "ffprobe video duration",
    ) -> float:
        """Return the duration of the first video stream, which audio padding cannot extend.

        Raises:
            RuntimeError: ffprobe failed or reported no positive duration.
        """
        cmd = [
            self._ffprobe_bin,
            "-v",
            "quiet",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=duration",
            "-of",
            "csv=p=0",
            str(video_path),
        ]
        completed = self._run_command(
            cmd,
            stage_name,
            timeout_sec=self._ffprobe_timeout_sec,
            cancel_event=cancel_event,
        )
        return self._parse_probed_duration(completed.stdout)

    @staticmethod
    def _parse_probed_duration(stdout: str | None) -> float:
        """Return the first positive number in ffprobe output; raise RuntimeError if none."""
        for line in (stdout or "").splitlines():
            try:
                value = float(line.strip().rstrip(","))
            except ValueError:
                continue
            if value > 0:
                return value
        raise RuntimeError("ffprobe reported no positive video duration")

    def _mezzanine_timeout_sec(self, probe: VideoProbeResult) -> float:
        """Timeout for the one-pass transcode: fixed base plus time proportional to the source."""
        return self._ffmpeg_timeout_sec + MEZZANINE_TIMEOUT_PER_SOURCE_SEC * max(
            0.0, probe.duration_sec
        )

    def _probe_keyframe_times(
        self, video_path: Path, cancel_event: threading.Event | None
    ) -> list[float]:
        """Return the sorted keyframe timestamps of the first video stream (empty if unknown)."""
        cmd = [
            self._ffprobe_bin,
            "-v",
            "quiet",
            "-select_streams",
            "v:0",
            "-show_entries",
            "packet=pts_time,flags",
            "-of",
            "csv=p=0",
            str(video_path),
        ]
        try:
            completed = self._run_command(
                cmd,
                "ffprobe mezzanine keyframes",
                timeout_sec=self._ffprobe_timeout_sec,
                cancel_event=cancel_event,
            )
        except FFmpegCancelledError:
            raise
        except (RuntimeError, TimeoutError) as exc:
            logger.warning("Keyframe probe failed (%s); using nominal chunk starts.", exc)
            return []
        times: list[float] = []
        for line in (completed.stdout or "").splitlines():
            pts, _, flags = line.partition(",")
            if "K" not in flags:
                continue
            try:
                times.append(float(pts))
            except ValueError:
                continue
        return sorted(times)

    @staticmethod
    def _snap_to_keyframe(start_sec: float, keyframes: list[float]) -> float:
        """Return the last keyframe time at or before ``start_sec`` (``start_sec`` if none)."""
        position = bisect.bisect_right(keyframes, start_sec + _KEYFRAME_EPSILON_SEC) - 1
        return keyframes[position] if position >= 0 else start_sec

    def _build_mezzanine_command(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        encoder: str,
        target_height: int,
        fps: float,
        keyframe_interval_sec: int,
    ) -> list[str]:
        # yuv420p requires even width and height; keep valid even heights unchanged.
        effective_height = target_height - (target_height % 2)
        gop_frames = max(1, round(keyframe_interval_sec * fps))
        cmd = [self._ffmpeg_bin, "-y", "-hide_banner", *self._hwaccel_args()]
        cmd += ["-i", str(video_path), *self._video_map_args(probe.video_stream_index)]
        if probe.has_audio:
            cmd += ["-map", "0:a:0?"]
        cmd += ["-vf", f"fps={fps},scale=-2:{effective_height}"]
        cmd += ["-c:v", encoder, *_ENCODER_QUALITY_ARGS.get(encoder, []), "-pix_fmt", "yuv420p"]
        # No B-frames: at the low mezzanine fps a B-frame reorder delay (e.g. 2 x 0.5 s) would
        # make `-c copy` chunks start late and drift against the audio track.
        cmd += ["-bf", "0", "-g", str(gop_frames)]
        cmd += ["-force_key_frames", f"expr:gte(t,n_forced*{keyframe_interval_sec})"]
        cmd += _ENCODER_FORCED_IDR_ARGS.get(encoder, [])
        if probe.has_audio:
            cmd += ["-c:a", "aac", "-ac", "1", "-ar", "16000", "-b:a", "32k"]
        else:
            cmd.append("-an")
        cmd += ["-movflags", _MOVFLAGS_FASTSTART, str(output_path)]
        return cmd

    @staticmethod
    def _video_map_args(video_stream_index: int | None) -> list[str]:
        """Map the probed video stream explicitly (first video stream when it is unknown)."""
        return ["-map", "0:v:0" if video_stream_index is None else f"0:{video_stream_index}"]

    def _hwaccel_args(self, hwaccel: str | None = None) -> list[str]:
        selected = self._hwaccel if hwaccel is None else hwaccel
        if selected in ("", HWACCEL_DISABLED):
            return []
        return ["-hwaccel", selected]

    def _video_encoder_candidates(self, cancel_event: threading.Event | None) -> list[str]:
        """Return the ordered encoders to try (always ending with ``libx264``)."""
        with self._encoder_lock:
            if self._encoder_candidates is None:
                self._encoder_candidates = self._detect_video_encoders(cancel_event)
            return list(self._encoder_candidates)

    def _discard_video_encoder(self, encoder: str) -> None:
        with self._encoder_lock:
            if self._encoder_candidates is not None and encoder in self._encoder_candidates:
                self._encoder_candidates.remove(encoder)

    def _detect_video_encoders(self, cancel_event: threading.Event | None) -> list[str]:
        if self._video_encoder_setting != "auto":
            explicit = [self._video_encoder_setting]
            return explicit if explicit == [LIBX264_ENCODER] else [*explicit, LIBX264_ENCODER]
        try:
            completed = self._run_command(
                [self._ffmpeg_bin, "-hide_banner", "-encoders"],
                "ffmpeg encoder probe",
                timeout_sec=_ENCODER_PROBE_TIMEOUT_SEC,
                cancel_event=cancel_event,
            )
        except FFmpegCancelledError:
            raise
        except (RuntimeError, TimeoutError) as exc:
            logger.warning("Encoder auto-detection failed (%s); using %s.", exc, LIBX264_ENCODER)
            return [LIBX264_ENCODER]
        available = {
            match.group(1)
            for line in (completed.stdout or "").splitlines()
            if (match := _ENCODER_LINE_PATTERN.match(line))
        }
        candidates = [name for name in ENCODER_PRIORITY if name in available]
        if LIBX264_ENCODER not in candidates:
            candidates.append(LIBX264_ENCODER)
        logger.info("H.264 encoder candidates for the Pass 1 mezzanine: %s.", candidates)
        return candidates

    def supports_hdr_tone_mapping(self, cancel_event: threading.Event | None = None) -> bool:
        """Return whether this FFmpeg build has every filter of :data:`HDR_TO_SDR_FILTER`.

        The answer is cached for the life of the client. Minimal builds lack ``zscale``; HDR
        sources are then converted without tone mapping instead of failing.
        """
        with self._filter_lock:
            if self._hdr_tone_mapping is None:
                self._hdr_tone_mapping = self._detect_hdr_tone_mapping(cancel_event)
            return self._hdr_tone_mapping

    def _detect_hdr_tone_mapping(self, cancel_event: threading.Event | None) -> bool:
        try:
            completed = self._run_command(
                [self._ffmpeg_bin, "-hide_banner", "-filters"],
                "ffmpeg filter probe",
                timeout_sec=_FILTER_PROBE_TIMEOUT_SEC,
                cancel_event=cancel_event,
            )
        except FFmpegCancelledError:
            raise
        except (RuntimeError, TimeoutError) as exc:
            logger.warning("Filter detection failed (%s); HDR video is not tone-mapped.", exc)
            return False
        available = {
            match.group(1)
            for line in (completed.stdout or "").splitlines()
            if (match := _FILTER_LINE_PATTERN.match(line))
        }
        missing = sorted(_HDR_TO_SDR_REQUIRED_FILTERS - available)
        if missing:
            logger.warning(
                "FFmpeg has no %s filter; HDR video is not tone-mapped.", " or ".join(missing)
            )
        return not missing

    def _needs_tone_mapping(
        self, color_transfer: str | None, cancel_event: threading.Event | None
    ) -> bool:
        """Only HDR sources trigger the filter check, so SDR video costs nothing extra."""
        return is_hdr_transfer(color_transfer) and self.supports_hdr_tone_mapping(cancel_event)

    def transcode_review_segment(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        layout: ReviewSegmentLayout,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Transcode one source clip into a uniform 8-bit SDR H.264 segment of the review video.

        Segments of one ``layout`` family can be joined with :meth:`concat_review_segments`
        without re-encoding. HDR clips are tone-mapped to BT.709 when FFmpeg supports it. Encoders
        fall back like in :meth:`create_mezzanine`.

        Args:
            video_path: Source clip.
            probe: Result of :meth:`probe` for the source clip.
            output_path: Destination ``.mp4`` file; overwritten.
            layout: Canvas, frame rate, audio presence and position of the clip on the canvas.
            cancel_event: Stops FFmpeg as soon as it is set.

        Returns:
            Name of the video encoder that produced the segment.

        Raises:
            FFmpegCancelledError: ``cancel_event`` was set.
            RuntimeError: Every encoder failed.
            TimeoutError: The transcode exceeded its time budget.
        """
        tone_map = self._needs_tone_mapping(probe.color_transfer, cancel_event)

        def build_command(encoder: str) -> list[str]:
            return self._build_review_segment_command(
                video_path, probe, output_path, layout, encoder, tone_map
            )

        encoder, elapsed_sec = self._encode_with_fallback(
            build_command,
            "ffmpeg review segment",
            self._review_timeout_sec(probe.duration_sec),
            cancel_event,
        )
        logger.info(
            "Review segment '%s' built with video encoder '%s' in %.1fs.",
            output_path.name,
            encoder,
            elapsed_sec,
        )
        return encoder

    def _review_timeout_sec(self, duration_sec: float) -> float:
        """Transcoding and joining both process the whole video, so longer video gets more time."""
        return self._ffmpeg_timeout_sec + REVIEW_TIMEOUT_PER_SOURCE_SEC * duration_sec

    def _build_review_segment_command(
        self,
        video_path: Path,
        probe: VideoProbeResult,
        output_path: Path,
        layout: ReviewSegmentLayout,
        encoder: str,
        tone_map: bool,
    ) -> list[str]:
        cmd = [self._ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
        cmd += [*self._hwaccel_args(), "-i", str(video_path)]
        synthesize_silence = layout.has_audio and not probe.has_audio
        video_end_sec = probe.video_duration_sec or probe.duration_sec
        audio_end = f"{video_end_sec + _REVIEW_AUDIO_MARGIN_SEC:.3f}"
        if synthesize_silence:
            cmd += ["-f", "lavfi", "-t", audio_end, "-i", _REVIEW_SILENCE_SOURCE]
        cmd += self._video_map_args(probe.video_stream_index)
        if layout.has_audio:
            cmd += ["-map", "1:a:0" if synthesize_silence else "0:a:0"]
        cmd += ["-vf", self._review_filters(layout, tone_map)]
        cmd += ["-c:v", encoder, *self._review_rate_args.get(encoder, []), "-pix_fmt", "yuv420p"]
        cmd += ["-g", str(max(1, round(REVIEW_KEYFRAME_INTERVAL_SEC * layout.fps)))]
        cmd += ["-force_key_frames", f"expr:gte(t,n_forced*{REVIEW_KEYFRAME_INTERVAL_SEC})"]
        cmd += [*_ENCODER_FORCED_IDR_ARGS.get(encoder, []), *_BT709_OUTPUT_ARGS]
        if layout.has_audio and not synthesize_silence:
            bounds = f"atrim=end={audio_end},apad=whole_dur={audio_end}"
            cmd += ["-af", f"{_REVIEW_AUDIO_FILTER},{bounds}"]
        cmd += self._review_audio_args(layout.has_audio)
        # Chapters would add a data track to some segments only and break the concatenation.
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1"]
        cmd += ["-movflags", _MOVFLAGS_FASTSTART, str(output_path)]
        return cmd

    @staticmethod
    def _review_filters(layout: ReviewSegmentLayout, tone_map: bool) -> str:
        """Return the video filters: constant frame rate, scaling, SDR colors, then black bars.

        ``start_time=0`` repeats the first frame when the video starts after the audio, so review
        and source times stay aligned. Tone mapping comes after scaling, on far fewer pixels.
        """
        x, y, width, height = layout.content_rect
        scale = f"scale={width}:{height}"
        if tone_map:
            colors = [scale, HDR_TO_SDR_FILTER]
        else:
            colors = [f"{scale}:out_color_matrix=bt709:out_range=tv", "format=yuv420p"]
        bars = (
            []
            if layout.fills_canvas
            else [f"pad={layout.canvas_width}:{layout.canvas_height}:{x}:{y}:black"]
        )
        filters = [f"fps={layout.fps}:start_time=0", *colors, *bars, "setsar=1", _BT709_TAGS_FILTER]
        return ",".join(filters)

    @staticmethod
    def _review_audio_args(has_audio: bool) -> list[str]:
        if not has_audio:
            return ["-an"]
        sample_rate = str(REVIEW_AUDIO_SAMPLE_RATE)
        return ["-c:a", "aac", "-ac", "1", "-ar", sample_rate, "-b:a", "96k", "-shortest"]

    def concat_review_segments(
        self,
        list_path: Path,
        output_path: Path,
        duration_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        """Join review segments without re-encoding.

        Args:
            list_path: FFmpeg concat list with segment names relative to its own folder.
            output_path: Destination ``.mp4`` file; overwritten.
            duration_sec: Total length of the segments, which sets the time limit.
            cancel_event: Stops FFmpeg as soon as it is set.

        Returns:
            ``output_path``, once the video has been written.
        """
        cmd = [self._ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-nostdin"]
        # Without -copyts the AAC priming samples would shift the whole video by about 21 ms.
        cmd += ["-copyts", "-f", "concat", "-safe", "0", "-i", str(list_path)]
        cmd += ["-c", "copy", "-movflags", _MOVFLAGS_FASTSTART, str(output_path)]
        self._run_command(
            cmd,
            "ffmpeg review concat",
            timeout_sec=self._review_timeout_sec(duration_sec),
            cancel_event=cancel_event,
        )
        return output_path

    def extract_window_frames(
        self,
        video_path: Path,
        center_sec: float,
        half_window_sec: float,
        total_duration_sec: float,
        sample_fps: float,
        frame_width: int,
        frame_height: int,
        detector_input_width: int | None = None,
        cancel_event: threading.Event | None = None,
        video_stream_index: int | None = None,
    ) -> list[ExtractedFrame]:
        """Stream frames in a narrow [t - d, t + d] window through an ffmpeg ``rawvideo`` pipe.

        Nothing is written to disk. Each native frame is downscaled to ``detector_input_width``
        for detection and kept only as a compact JPEG copy for later cap cropping, so peak RAM
        per window stays far below holding every raw 4K frame.

        Args:
            frame_width: Display width (from :meth:`probe`, rotation-aware), needed to slice the
                raw stream, because FFmpeg emits frames in display orientation.
            frame_height: Display height (from :meth:`probe`, rotation-aware).
            detector_input_width: Detection image width; ``None`` keeps native resolution.
            video_stream_index: Stream index selected by :meth:`probe`; mapped explicitly.
        """
        if frame_width < 2 or frame_height < 2:
            raise ValueError("frame_width and frame_height must be at least 2 pixels.")
        win_start = max(0.0, center_sec - half_window_sec)
        win_end = min(total_duration_sec, center_sec + half_window_sec)
        win_dur = max(0.25, win_end - win_start)
        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin"]
        cmd += self._hwaccel_args(self._extraction_hwaccel)
        if self._extraction_threads > 0:
            cmd += ["-threads", str(self._extraction_threads)]
        cmd += ["-ss", f"{win_start:.3f}", "-i", str(video_path), "-t", f"{win_dur:.3f}"]
        cmd += [*self._video_map_args(video_stream_index), "-an", "-sn"]
        cmd += ["-vf", f"fps={sample_fps}"]
        cmd += _RAW_BGR_OUTPUT_ARGS

        extracted: list[ExtractedFrame] = []
        with _RawFrameStream(
            cmd,
            frame_bytes=frame_width * frame_height * 3,
            stage_name="ffmpeg pass2 window extraction",
            timeout_sec=self._ffmpeg_timeout_sec,
            cancel_event=cancel_event,
        ) as stream:
            while (raw := stream.read_frame()) is not None:
                idx = len(extracted)
                native = np.frombuffer(raw, dtype=np.uint8).reshape(frame_height, frame_width, 3)
                video_time = min(total_duration_sec, win_start + idx / sample_fps)
                extracted.append(
                    self._to_extracted_frame(idx, video_time, native, detector_input_width)
                )
            stream.finish()
        return extracted

    def iter_sampled_frames(
        self,
        video_path: Path,
        sample_fps: float,
        frame_size: tuple[int, int],
        *,
        output_width: int,
        duration_sec: float,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[np.ndarray]:
        """Decode a whole video once and yield small frames at a steady rate.

        Frame ``n`` shows the video at about ``n / sample_fps`` seconds. Frames that no other
        frame refers to are not decoded, which saves about a third of the time; the closest
        decoded frame takes their place. At a rate that the keyframes of a review video can
        serve, nothing else is decoded.

        Args:
            video_path: Video to read.
            sample_fps: Frames per second of the video to yield.
            frame_size: Width and height of the video.
            output_width: Width of the yielded frames; their height keeps the proportions.
            duration_sec: Duration of the video, which sets the time limit.
            cancel_event: Stops FFmpeg as soon as it is set.

        Yields:
            BGR arrays. Each one is only valid until the next one is requested.

        Raises:
            FFmpegCancelledError: ``cancel_event`` was set.
            RuntimeError: FFmpeg could not decode the video.
            TimeoutError: The time limit was exceeded.
        """
        # Like ``scale=<width>:-2``, but the size of the raw frames has to be known here.
        height = 2 * max(1, round(output_width * frame_size[1] / frame_size[0] / 2))
        has_enough_keyframes = sample_fps * REVIEW_KEYFRAME_INTERVAL_SEC <= 1.0
        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin"]
        cmd += self._hwaccel_args(self._extraction_hwaccel)
        cmd += ["-skip_frame", "nokey" if has_enough_keyframes else "noref"]
        cmd += ["-i", str(video_path), *self._video_map_args(None), "-an", "-sn"]
        cmd += ["-vf", f"fps={sample_fps:g},scale={output_width}:{height}", *_RAW_BGR_OUTPUT_ARGS]
        with _RawFrameStream(
            cmd,
            frame_bytes=output_width * height * 3,
            stage_name="ffmpeg sampled frames",
            timeout_sec=max(
                self._ffmpeg_timeout_sec, duration_sec * MEZZANINE_TIMEOUT_PER_SOURCE_SEC
            ),
            cancel_event=cancel_event,
        ) as stream:
            while (raw := stream.read_frame()) is not None:
                yield np.frombuffer(raw, dtype=np.uint8).reshape(height, output_width, 3)
            stream.finish()

    def extract_frame_at(
        self,
        video_path: Path,
        time_sec: float,
        frame_width: int,
        frame_height: int,
        cancel_event: threading.Event | None = None,
        video_stream_index: int | None = None,
    ) -> np.ndarray | None:
        """Decode the first frame at or after ``time_sec`` (accurate seek) as a BGR array.

        Unlike :meth:`extract_window_frames` no ``fps`` filter is involved, so the frame is
        exactly the one shown at ``time_sec``. Returns ``None`` past the end of the video.
        """
        if frame_width < 2 or frame_height < 2:
            raise ValueError("frame_width and frame_height must be at least 2 pixels.")
        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin"]
        cmd += ["-ss", f"{max(0.0, time_sec):.3f}", "-i", str(video_path)]
        cmd += [*self._video_map_args(video_stream_index), "-an", "-sn", _FRAME_COUNT_OPTION, "1"]
        cmd += _RAW_BGR_OUTPUT_ARGS
        return self._read_single_frame(
            cmd,
            (frame_width, frame_height),
            "ffmpeg single frame extraction",
            self._ffmpeg_timeout_sec,
            cancel_event,
        )

    def extract_cropped_frame_at(
        self,
        video_path: Path,
        time_sec: float,
        crop_rect: PixelRect,
        output_size: tuple[int, int] | None = None,
        *,
        color_transfer: str | None = None,
        video_stream_index: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> np.ndarray | None:
        """Decode a native-resolution region of the first frame at or after ``time_sec``.

        Args:
            video_path: Source clip.
            time_sec: Position in the source clip.
            crop_rect: Region in display-orientation source pixels. All four values must be even,
                because FFmpeg rounds odd ones down on chroma-subsampled video.
            output_size: Optional even ``(width, height)`` to downscale the region to.
            color_transfer: Transfer of the source from :meth:`probe`; HDR regions are tone-mapped
                to SDR when FFmpeg supports it.
            video_stream_index: Stream index selected by :meth:`probe`; mapped explicitly.
            cancel_event: Stops FFmpeg as soon as it is set.

        Returns:
            The region as a BGR array, or ``None`` past the end of the video.

        Raises:
            ValueError: ``crop_rect`` is smaller than 2x2 pixels, odd or negative.
            RuntimeError: FFmpeg could not decode the clip.
        """
        _require_even_rect(crop_rect)
        x, y, width, height = crop_rect
        filters = [f"crop={width}:{height}:{x}:{y}"]
        if output_size is not None:
            filters.append(f"scale={output_size[0]}:{output_size[1]}")
        if self._needs_tone_mapping(color_transfer, cancel_event):
            filters.append(HDR_TO_SDR_FILTER)
        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin"]
        cmd += ["-ss", f"{max(0.0, time_sec):.3f}", "-i", str(video_path)]
        cmd += [*self._video_map_args(video_stream_index), "-an", "-sn", _FRAME_COUNT_OPTION, "1"]
        cmd += ["-vf", ",".join(filters), *_RAW_BGR_OUTPUT_ARGS]
        return self._read_single_frame(
            cmd,
            output_size or (width, height),
            "ffmpeg native crop extraction",
            min(NATIVE_CROP_TIMEOUT_SEC, self._ffmpeg_timeout_sec),
            cancel_event,
        )

    def extract_cropped_frames(
        self,
        video_path: Path,
        times_sec: Sequence[float],
        crop_rect: PixelRect,
        *,
        color_transfer: str | None = None,
        video_stream_index: int | None = None,
        cancel_event: threading.Event | None = None,
    ) -> list[np.ndarray]:
        """Decode one native-resolution region of several frames with a single seek.

        Every frame is the one that :meth:`extract_cropped_frame_at` returns for its time. The
        clip is decoded once from the first to the last of them, so times that are close together
        cost hardly more than one.

        Args:
            video_path: Source clip.
            times_sec: Positions in the source clip, in rising order.
            crop_rect: See :meth:`extract_cropped_frame_at`.
            color_transfer: See :meth:`extract_cropped_frame_at`.
            video_stream_index: Stream index selected by :meth:`probe`; mapped explicitly.
            cancel_event: Stops FFmpeg as soon as it is set.

        Returns:
            The regions as BGR arrays. There are fewer than times if the video ends before the
            last one or shows one frame at two of them.

        Raises:
            ValueError: There are no times, they do not rise, or ``crop_rect`` is not valid.
            RuntimeError: FFmpeg could not decode the clip.
        """
        _require_even_rect(crop_rect)
        if not times_sec or any(second <= first for first, second in pairwise(times_sec)):
            raise ValueError("times_sec needs at least one time, in rising order.")
        x, y, width, height = crop_rect
        start_sec = round(max(0.0, times_sec[0]), 3)
        filters = [_first_frames_filter([t - start_sec for t in times_sec])]
        filters.append(f"crop={width}:{height}:{x}:{y}")
        if self._needs_tone_mapping(color_transfer, cancel_event):
            filters.append(HDR_TO_SDR_FILTER)
        cmd = [self._ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin"]
        # Without its own end the search for a missing frame would decode the rest of the clip.
        cmd += ["-ss", f"{start_sec:.3f}"]
        cmd += ["-t", f"{times_sec[-1] - start_sec + _BATCH_TAIL_SEC:.3f}", "-i", str(video_path)]
        cmd += [*self._video_map_args(video_stream_index), "-an", "-sn"]
        # The frames are far apart; FFmpeg would fill the gaps with copies.
        cmd += ["-fps_mode", "passthrough", _FRAME_COUNT_OPTION, str(len(times_sec))]
        cmd += ["-vf", ",".join(filters), *_RAW_BGR_OUTPUT_ARGS]
        images: list[np.ndarray] = []
        with _RawFrameStream(
            cmd,
            frame_bytes=width * height * 3,
            stage_name="ffmpeg native crop batch",
            timeout_sec=min(NATIVE_CROP_TIMEOUT_SEC, self._ffmpeg_timeout_sec),
            cancel_event=cancel_event,
        ) as stream:
            while (raw := stream.read_frame()) is not None:
                frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
                images.append(frame.copy())
            stream.finish()
        return images

    @staticmethod
    def _read_single_frame(
        cmd: list[str],
        frame_size: tuple[int, int],
        stage_name: str,
        timeout_sec: float,
        cancel_event: threading.Event | None,
    ) -> np.ndarray | None:
        """Run ``cmd`` and return its first raw BGR frame, or ``None`` when it emits none."""
        width, height = frame_size
        with _RawFrameStream(
            cmd,
            frame_bytes=width * height * 3,
            stage_name=stage_name,
            timeout_sec=timeout_sec,
            cancel_event=cancel_event,
        ) as stream:
            raw = stream.read_frame()
            stream.finish()
        if raw is None:
            return None
        return np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3).copy()

    @staticmethod
    def _to_extracted_frame(
        index: int,
        video_time_sec: float,
        native_bgr: np.ndarray,
        detector_input_width: int | None,
    ) -> ExtractedFrame:
        height, width = native_bgr.shape[:2]
        if detector_input_width is None or width <= detector_input_width:
            return ExtractedFrame(
                index=index, video_time_sec=video_time_sec, image_bgr=native_bgr.copy()
            )
        detection_height = max(2, round(height * detector_input_width / width))
        detection_image = cv2.resize(
            native_bgr,
            (detector_input_width, detection_height),
            interpolation=cv2.INTER_AREA,
        )
        ok, encoded = cv2.imencode(
            ".jpg", native_bgr, [cv2.IMWRITE_JPEG_QUALITY, NATIVE_JPEG_QUALITY]
        )
        if not ok:
            raise RuntimeError(f"Failed to compress native copy of Pass 2 frame {index}.")
        return ExtractedFrame(
            index=index,
            video_time_sec=video_time_sec,
            image_bgr=detection_image,
            native_width=width,
            native_height=height,
            native_jpeg=encoded.tobytes(),
        )

    @staticmethod
    def compute_chunk_windows(
        total_duration_sec: float,
        chunk_duration_sec: int,
        overlap_sec: int,
    ) -> list[tuple[float, float]]:
        """Compute deterministic overlapping [start, end] time ranges covering the full video.

        A trailing window shorter than half a chunk is not emitted as a separate, heavily
        overlapping chunk: the previous window is extended to the end of the clip instead (so a
        240.24 s clip yields ``[(0, 120), (105, 240.24)]``). Every window start stays on the
        regular chunk step, which is a multiple of the keyframe interval. A clip no longer than
        one chunk yields one window.
        """
        if total_duration_sec <= 0:
            return []
        if total_duration_sec <= chunk_duration_sec:
            return [(0.0, round(total_duration_sec, 3))]

        step = max(1, chunk_duration_sec - overlap_sec)
        windows: list[tuple[float, float]] = []
        cursor = 0.0
        while True:
            end_sec = min(total_duration_sec, cursor + chunk_duration_sec)
            windows.append((cursor, end_sec))
            if end_sec >= total_duration_sec:
                break
            cursor += step

        windows = FFmpegClient._merge_short_tail(windows, chunk_duration_sec)
        return [(round(start, 3), round(end, 3)) for start, end in windows]

    @staticmethod
    def _merge_short_tail(
        windows: list[tuple[float, float]],
        chunk_duration_sec: int,
    ) -> list[tuple[float, float]]:
        """Fold a trailing window shorter than half a chunk into the previous window."""
        tail_start, tail_end = windows[-1]
        if len(windows) < 2 or tail_end - tail_start >= MIN_TAIL_FRACTION * chunk_duration_sec:
            return windows
        previous_start, _ = windows[-2]
        return [*windows[:-2], (previous_start, tail_end)]

    @staticmethod
    def _parse_frame_rate(raw_rate: str) -> float:
        try:
            if "/" in raw_rate:
                value = float(Fraction(raw_rate))
                return round(value, 3) if value > 0 else 30.0
            value = float(raw_rate)
            return round(value, 3) if value > 0 else 30.0
        except (ValueError, ZeroDivisionError):
            return 30.0

    @staticmethod
    def _parse_duration(video_stream: dict[str, Any], fmt: dict[str, Any]) -> float:
        for candidate in (fmt.get("duration"), video_stream.get("duration")):
            value = FFmpegClient._positive_seconds(candidate)
            if value is not None:
                return value
        raise RuntimeError("Unable to determine positive video duration from ffprobe metadata.")

    @staticmethod
    def _positive_seconds(value: Any) -> float | None:
        """Parse a duration reported by ffprobe; ``None`` when it is missing or unusable."""
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return None
        return seconds if seconds > 0 else None

    @staticmethod
    def _run_command(
        cmd: list[str],
        stage_name: str,
        *,
        timeout_sec: float = DEFAULT_FFMPEG_TIMEOUT_SEC,
        cancel_event: threading.Event | None = None,
        poll_interval_sec: float = 0.1,
    ) -> subprocess.CompletedProcess[str]:
        proc = FFmpegClient._spawn_text_process(cmd, stage_name, cancel_event)
        with proc:
            stdout, stderr = FFmpegClient._communicate_until_done(
                proc,
                stage_name,
                timeout_sec=timeout_sec,
                cancel_event=cancel_event,
                poll_interval_sec=poll_interval_sec,
            )

        if proc.returncode != 0:
            stderr_tail = stderr.strip()[-600:]
            raise RuntimeError(f"{stage_name} failed (exit {proc.returncode}): {stderr_tail}")
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
        )

    @staticmethod
    def _spawn_text_process(
        cmd: list[str],
        stage_name: str,
        cancel_event: threading.Event | None,
    ) -> subprocess.Popen[str]:
        """Start ``cmd`` with text pipes, honouring a pre-set cancellation event."""
        if cancel_event is not None and cancel_event.is_set():
            raise FFmpegCancelledError(f"{stage_name} cancelled before subprocess start.")
        try:
            return subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f"Required binary '{cmd[0]}' for {stage_name} was not found on PATH."
            ) from exc

    @staticmethod
    def _communicate_until_done(
        proc: subprocess.Popen[str],
        stage_name: str,
        *,
        timeout_sec: float,
        cancel_event: threading.Event | None,
        poll_interval_sec: float,
    ) -> tuple[str, str]:
        """Wait for ``proc`` to exit, polling for cancellation until the deadline passes."""
        deadline = time.monotonic() + timeout_sec
        while True:
            if cancel_event is not None and cancel_event.is_set():
                FFmpegClient._terminate_process(proc)
                raise FFmpegCancelledError(f"{stage_name} cancelled while running.")
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                FFmpegClient._terminate_process(proc)
                raise TimeoutError(f"{stage_name} timed out after {timeout_sec:.1f}s.")
            slice_timeout = (
                min(remaining, poll_interval_sec) if cancel_event is not None else remaining
            )
            try:
                out, err = proc.communicate(timeout=slice_timeout)
            except subprocess.TimeoutExpired:
                continue
            return out or "", err or ""

    @staticmethod
    def _terminate_process(proc: subprocess.Popen[str]) -> None:
        if proc.poll() is not None:
            return
        try:
            proc.terminate()
            proc.communicate(timeout=2.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.communicate(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
        except OSError:
            pass
