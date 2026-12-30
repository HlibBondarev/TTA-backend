"""Cap crops of the tracked players with the resolution of the source clips."""

from __future__ import annotations

import logging
import threading
from collections.abc import Mapping, Sequence

import cv2
import numpy as np

from video_analyzer.media.ffmpeg_client import ExtractedFrame
from video_analyzer.pass2.crop_filters import CropSelectionContext
from video_analyzer.pass2.crop_selector import (
    CropCandidate,
    CropSelector,
    ObservationReport,
    SelectedCrops,
)
from video_analyzer.pass2.tracker import BBox, Tracklet, compute_cap_crop_box
from video_analyzer.sport.profile import DEFAULT_CAP_ZONE_GEOMETRY, CapZoneGeometry
from video_analyzer.studio.errors import StudioCropError, StudioError
from video_analyzer.studio.loupe import StudioCropRequest, StudioLoupe
from video_analyzer.studio.pass1_dual import check_cancelled
from video_analyzer.studio.project_models import StudioSegmentEntry, StudioSegmentMap

logger = logging.getLogger(__name__)

_MAX_CROP_SIZE_PX = 2048


class NativeCropSelector(CropSelector):
    """Chooses crops on the review video and cuts them from the source clip behind it.

    A cap is only a few dozen pixels wide in the review video. The source clips, often 4K or
    more, show its number at least twice as large.
    """

    def __init__(
        self,
        loupe: StudioLoupe,
        segment_map: StudioSegmentMap,
        cancel_event: threading.Event,
    ) -> None:
        """Create the selector for one review video.

        Args:
            loupe: Cuts the crops from the source clips.
            segment_map: Tells which source clip a moment of the review video comes from.
            cancel_event: Stops the work between two crops.
        """
        super().__init__()
        self._loupe = loupe
        self._segment_map = segment_map
        self._cancel_event = cancel_event

    def select_and_build_sheet(
        self,
        tracklet: Tracklet,
        frames: list[ExtractedFrame],
        max_crops: int = 6,
        selection_context: CropSelectionContext | None = None,
        observation_report: ObservationReport | None = None,
    ) -> SelectedCrops | None:
        """Return the sheet like :class:`CropSelector`, with native crops if they are available.

        The crops of the review video stay when the source clip has no more pixels or cannot be
        read, and when the tracked player spans two clips: that track is not to be trusted.
        """
        selected = super().select_and_build_sheet(
            tracklet, frames, max_crops, selection_context, observation_report
        )
        if selected is None or not self._has_sharper_source(selected.crops, frames):
            return selected
        geometry = selection_context.geometry if selection_context else DEFAULT_CAP_ZONE_GEOMETRY
        boxes = _relative_boxes(tracklet, frames, geometry)
        try:
            crops = self._cut_all(selected.crops, boxes)
        except StudioError as exc:
            logger.warning("The cap crops come from the review video: %s", exc)
            return selected
        return self._compose(crops, selected.has_ambiguous_cap) or selected

    def _has_sharper_source(
        self, crops: Sequence[CropCandidate], frames: Sequence[ExtractedFrame]
    ) -> bool:
        segments = {
            segment.segment_index: segment
            for segment in (self._segment_at(crop.video_time_sec) for crop in crops)
        }
        if len(segments) != 1:
            return False
        (segment,) = segments.values()
        return segment.source_width > frames[0].native_width

    def _segment_at(self, video_time_sec: float) -> StudioSegmentEntry:
        end_sec = self._segment_map.total_duration_sec
        return self._segment_map.resolve(min(video_time_sec, end_sec))[0]

    def _cut_all(
        self, crops: Sequence[CropCandidate], boxes: Mapping[int, BBox]
    ) -> list[CropCandidate]:
        """Cut all crops with one decoder, or one after the other if that does not work."""
        check_cancelled(self._cancel_event)
        requests = [self._request_of(crop, boxes[crop.frame_index]) for crop in crops]
        try:
            images = self._loupe.crop_together(self._segment_map, requests, self._cancel_event)
        except StudioError as exc:
            logger.info("The native crops are cut one by one: %s", exc)
            images = [
                self._cut(crop, request) for crop, request in zip(crops, requests, strict=True)
            ]
        return [
            CropCandidate(
                frame_index=crop.frame_index,
                video_time_sec=crop.video_time_sec,
                crop_bgr=image,
                sharpness_score=crop.sharpness_score,
                cap_ambiguous=crop.cap_ambiguous,
            )
            for crop, image in zip(crops, images, strict=True)
        ]

    def _request_of(self, crop: CropCandidate, box: BBox) -> StudioCropRequest:
        x0, y0, x1, y1 = box
        return StudioCropRequest(
            video_time_sec=min(crop.video_time_sec, self._segment_map.total_duration_sec),
            x=x0,
            y=y0,
            w=x1 - x0,
            h=y1 - y0,
            max_output_size=_MAX_CROP_SIZE_PX,
            format="png",
        )

    def _cut(self, crop: CropCandidate, request: StudioCropRequest) -> np.ndarray:
        check_cancelled(self._cancel_event)
        native = self._loupe.crop(self._segment_map, request)
        image = cv2.imdecode(np.frombuffer(native.image, dtype=np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise StudioCropError(f"The native crop at {crop.video_time_sec:.3f} s is damaged.")
        return image


def _relative_boxes(
    tracklet: Tracklet, frames: Sequence[ExtractedFrame], geometry: CapZoneGeometry
) -> dict[int, BBox]:
    """Return the cap box on every frame of a track, as fractions of the frame."""
    sizes = {frame.index: (frame.native_width, frame.native_height) for frame in frames}
    boxes = {}
    for seen in tracklet.observations:
        if seen.frame_index not in sizes:
            continue
        width, height = sizes[seen.frame_index]
        x0, y0, x1, y1 = compute_cap_crop_box(seen.bbox_xyxy, seen.cap_bbox_xyxy, geometry)
        boxes[seen.frame_index] = (
            max(0.0, x0 / width),
            max(0.0, y0 / height),
            min(1.0, x1 / width),
            min(1.0, y1 / height),
        )
    return boxes
