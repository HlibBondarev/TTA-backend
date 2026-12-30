"""The Loupe: native-resolution crops of the source clip behind a moment of the review video."""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from pydantic import Field

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient, PixelRect
from video_analyzer.schemas.draft import CamelCaseModel
from video_analyzer.studio.errors import (
    StudioCropError,
    StudioLoupeBusyError,
    StudioSourceMissingError,
)
from video_analyzer.studio.geometry import downscaled_size, native_crop_rect, union_rect
from video_analyzer.studio.project_models import StudioSegmentEntry, StudioSegmentMap

CropImageFormat = Literal["jpeg", "png"]
_FILE_EXTENSIONS: dict[CropImageFormat, str] = {"jpeg": ".jpg", "png": ".png"}

DEFAULT_MAX_CROPS_AT_ONCE = 2
# A waiting crop occupies a request thread, and the health check and the analysis endpoints need
# the same threads. Browsers open at most six HTTP/1.1 connections per server, so one viewer does
# not reach this limit.
MAX_WAITING_CROPS = 8
# Players may report a duration that the container rounded up a little past the last frame.
_END_TOLERANCE_SEC = 0.1
# Hides floating-point noise when a time is converted to a frame number.
_FRAME_EPSILON = 1e-3
# The last frame of a variable-frame-rate clip can start well before the end of the clip.
_LAST_FRAME_BACKOFF_SEC = 0.5


class StudioCropRequest(CamelCaseModel):
    """Region and format of a native crop; the box is relative to the review frame."""

    video_time_sec: float = Field(ge=0.0, allow_inf_nan=False)
    x: float = Field(default=0.0, ge=0.0, le=1.0)
    y: float = Field(default=0.0, ge=0.0, le=1.0)
    w: float = Field(default=1.0, gt=0.0, le=1.0)
    h: float = Field(default=1.0, gt=0.0, le=1.0)
    max_output_size: int = Field(default=1024, ge=64, le=2048)
    format: CropImageFormat = "jpeg"
    quality: int = Field(default=92, ge=50, le=100)


@dataclass(frozen=True, slots=True)
class NativeCrop:
    """An encoded native crop and where it was taken from."""

    image: bytes
    media_type: str
    width: int
    height: int
    source_path: Path
    source_offset_sec: float
    period_number: int
    crop_rect: PixelRect


@dataclass(frozen=True, slots=True)
class _NativeSpot:
    """Region of a source frame."""

    segment: StudioSegmentEntry
    frame_sec: float
    rect: PixelRect

    @property
    def seek_sec(self) -> float:
        """Time to search from: FFmpeg returns the first frame at or after it.

        Aiming half a frame early keeps the rounded time from skipping the wanted frame.
        """
        return max(0.0, self.frame_sec - 0.5 / self.segment.source_fps)

    @property
    def source_path(self) -> Path:
        """File of the source clip."""
        return Path(self.segment.source_path)


class StudioLoupe:
    """Extracts native crops with short FFmpeg calls."""

    def __init__(
        self,
        ffmpeg: FFmpegClient,
        max_crops_at_once: int = DEFAULT_MAX_CROPS_AT_ONCE,
        max_waiting_crops: int = MAX_WAITING_CROPS,
        decoder_slots: threading.BoundedSemaphore | None = None,
    ) -> None:
        """Create the Loupe.

        Args:
            ffmpeg: Client that decodes the source clips.
            max_crops_at_once: Every 4K HEVC decoder needs over 1 GB of RAM.
            max_waiting_crops: Further requests that wait for their turn; the rest is refused.
            decoder_slots: Just as many slots, if other decoders have to share them.
        """
        self._ffmpeg = ffmpeg
        self._slots = decoder_slots or threading.BoundedSemaphore(max_crops_at_once)
        self._places = threading.BoundedSemaphore(max_crops_at_once + max_waiting_crops)

    def crop(self, segment_map: StudioSegmentMap, request: StudioCropRequest) -> NativeCrop:
        """Return the requested region of the source frame that the review video shows.

        The crop keeps the native pixels unless it exceeds ``max_output_size``.

        Raises:
            StudioCropError: The frame could not be decoded or encoded.
            StudioLoupeBusyError: Too many crops are waiting already.
            StudioSourceMissingError: The source clip is not on disk.
            StudioTimeRangeError: The time is after the end of the review video.
        """
        if not self._places.acquire(blocking=False):
            raise StudioLoupeBusyError("Too many native crops at once; retry in a moment.")
        try:
            return self._crop(segment_map, request)
        finally:
            self._places.release()

    def crop_together(
        self,
        segment_map: StudioSegmentMap,
        requests: Sequence[StudioCropRequest],
        cancel_event: threading.Event | None = None,
    ) -> list[np.ndarray]:
        """Return the regions of several moments that are close together, with a single decoder.

        The clip is decoded once, and the images are never encoded. Every image has the pixels
        that :meth:`crop` would return without a loss.

        Args:
            segment_map: Tells which source clip a moment of the review video comes from.
            requests: Regions of one source clip; their image format is ignored.
            cancel_event: Stops FFmpeg.

        Returns:
            One BGR image per request, in the same order.

        Raises:
            FFmpegCancelledError: ``cancel_event`` was set.
            StudioCropError: The moments belong to several clips, or a frame could not be decoded.
            StudioError: See :meth:`crop`.
        """
        if not self._places.acquire(blocking=False):
            raise StudioLoupeBusyError("Too many native crops at once; retry in a moment.")
        try:
            return self._crop_together(segment_map, requests, cancel_event)
        finally:
            self._places.release()

    def _crop_together(
        self,
        segment_map: StudioSegmentMap,
        requests: Sequence[StudioCropRequest],
        cancel_event: threading.Event | None,
    ) -> list[np.ndarray]:
        spots = [_spot_of(segment_map, request) for request in requests]
        if len({spot.segment.segment_index for spot in spots}) != 1:
            raise StudioCropError("Native crops of one batch must come from one source clip.")
        area = union_rect([spot.rect for spot in spots])
        times_sec = sorted({spot.seek_sec for spot in spots})
        images = self._decode_together(spots[0], times_sec, area, cancel_event)
        if len(images) != len(times_sec):
            raise StudioCropError(
                f"'{spots[0].source_path.name}' has only {len(images)} of {len(times_sec)} frames."
            )
        frames = dict(zip(times_sec, images, strict=True))
        return [
            _cut_out(frames[spot.seek_sec], area, spot.rect, request.max_output_size)
            for spot, request in zip(spots, requests, strict=True)
        ]

    def _decode_together(
        self,
        spot: _NativeSpot,
        times_sec: Sequence[float],
        area: PixelRect,
        cancel_event: threading.Event | None,
    ) -> list[np.ndarray]:
        try:
            with self._slots:
                return self._ffmpeg.extract_cropped_frames(
                    spot.source_path,
                    times_sec,
                    area,
                    color_transfer=spot.segment.source_color_transfer,
                    video_stream_index=spot.segment.source_video_stream_index,
                    cancel_event=cancel_event,
                )
        except FFmpegCancelledError:
            raise
        except (RuntimeError, TimeoutError) as exc:
            raise StudioCropError(f"The native frames could not be decoded: {exc}") from exc

    def _crop(self, segment_map: StudioSegmentMap, request: StudioCropRequest) -> NativeCrop:
        spot = _spot_of(segment_map, request)
        image = self._extract(spot, request.max_output_size)
        height, width = image.shape[:2]
        return NativeCrop(
            image=_encode(image, request.format, request.quality),
            media_type=f"image/{request.format}",
            width=width,
            height=height,
            source_path=spot.source_path,
            source_offset_sec=spot.frame_sec,
            period_number=spot.segment.period_number,
            crop_rect=spot.rect,
        )

    def _extract(self, spot: _NativeSpot, max_size: int) -> np.ndarray:
        for time_sec in (spot.seek_sec, max(0.0, spot.seek_sec - _LAST_FRAME_BACKOFF_SEC)):
            image = self._decode(spot, time_sec, max_size)
            if image is not None:
                return image
        raise StudioCropError(f"'{spot.source_path.name}' has no frame at {spot.frame_sec:.3f} s.")

    def _decode(self, spot: _NativeSpot, time_sec: float, max_size: int) -> np.ndarray | None:
        try:
            with self._slots:
                return self._ffmpeg.extract_cropped_frame_at(
                    spot.source_path,
                    time_sec,
                    spot.rect,
                    downscaled_size(spot.rect[2], spot.rect[3], max_size),
                    color_transfer=spot.segment.source_color_transfer,
                    video_stream_index=spot.segment.source_video_stream_index,
                )
        except (RuntimeError, TimeoutError) as exc:
            raise StudioCropError(f"The native frame could not be decoded: {exc}") from exc


def _spot_of(segment_map: StudioSegmentMap, request: StudioCropRequest) -> _NativeSpot:
    """Return the region of the source frame that the review video shows."""
    segment, offset_sec = segment_map.resolve(_within_duration(request, segment_map))
    source_path = Path(segment.source_path)
    if not source_path.is_file():
        raise StudioSourceMissingError(f"Source clip not found: {source_path}")
    # The review video shows the frame that started last, not one between two frames.
    review_frame = math.floor(offset_sec * segment_map.review_fps + _FRAME_EPSILON)
    rect = native_crop_rect(
        (request.x, request.y, request.w, request.h),
        segment.content_box_normalized,
        segment.source_width,
        segment.source_height,
    )
    return _NativeSpot(segment, review_frame / segment_map.review_fps, rect)


def _cut_out(image: np.ndarray, area: PixelRect, rect: PixelRect, max_size: int) -> np.ndarray:
    """Return a region of a source frame, of which ``image`` shows only ``area``."""
    left, top = rect[0] - area[0], rect[1] - area[1]
    region = image[top : top + rect[3], left : left + rect[2]]
    size = downscaled_size(rect[2], rect[3], max_size)
    if size is None:
        return region.copy()
    return cv2.resize(region, size, interpolation=cv2.INTER_AREA)


def _within_duration(request: StudioCropRequest, segment_map: StudioSegmentMap) -> float:
    """Return the requested time, moved back to the end when it overshoots by a rounding error."""
    end_sec = segment_map.total_duration_sec
    is_rounding_error = end_sec < request.video_time_sec <= end_sec + _END_TOLERANCE_SEC
    return end_sec if is_rounding_error else request.video_time_sec


def _encode(image: np.ndarray, image_format: CropImageFormat, quality: int) -> bytes:
    params = [cv2.IMWRITE_JPEG_QUALITY, quality] if image_format == "jpeg" else []
    succeeded, encoded = cv2.imencode(_FILE_EXTENSIONS[image_format], image, params)
    if not succeeded:
        raise StudioCropError(f"The native crop could not be encoded as {image_format}.")
    return encoded.tobytes()
