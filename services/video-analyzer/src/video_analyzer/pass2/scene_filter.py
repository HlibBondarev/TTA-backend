"""Water region and world-static suppression of Pass 2 ball and player detections (#204).

Pass 2 used to keep the most confident ball of every frame, wherever it was. Static poolside
cones, trees and lane-rope floats often out-scored the real ball, and spectators on the
bleachers were tracked as players. This module removes that clutter:

* **Water mask.** :func:`build_water_mask` finds the pool water of a window (see
  :class:`~video_analyzer.sport.profile.WaterMaskSpec`), or takes a runtime pool polygon.
* **Players** must stand in the water: the bottom band of the box must be water.
* **Balls** are never rejected for being outside the water alone. A ball in flight crosses the
  deck, the bleachers and the sky in a sideline view (v4: dozens of real airborne samples).
  Instead, a candidate seen at one camera-compensated world position is static clutter: on
  enough frames anywhere (``WORLD_STATIC``), or already on two frames outside the water
  (``OUTSIDE_WATER``).
* **Selection** ranks the remaining candidates of a frame by confidence times consistency with
  the previous accepted ball, and ranks a candidate outside the water lower
  (``NOT_SELECTED`` for the rest).

The ball functions are pure and work on :class:`BallSighting`, so the live tracker and the
offline replay share one implementation.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from math import ceil, floor, hypot

import cv2
import numpy as np

from video_analyzer.media.ffmpeg_client import ExtractedFrame
from video_analyzer.sport.profile import BallFilterSpec, WaterMaskSpec

BBox = tuple[float, float, float, float]
Affine = tuple[float, float, float, float, float, float]
"""Row-major 2x3 affine ``(a, b, tx, c, d, ty)``: ``x' = a*x + b*y + tx``, ``y' = c*x+d*y+ty``."""
Point = tuple[float, float]

IDENTITY: Affine = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0)
_MIN_DETERMINANT = 1e-9
_MIN_POLYGON_POINTS = 3
_HSV_CHANNEL_MAX = 255


class RejectReason(StrEnum):
    """Why a ball or player detection was dropped before tracking and actor scoring."""

    OUTSIDE_WATER = "OUTSIDE_WATER"
    WORLD_STATIC = "WORLD_STATIC"
    NOT_SELECTED = "NOT_SELECTED"


class WaterMaskSource(StrEnum):
    """Where the water mask of a window came from."""

    FRAMES = "FRAMES"
    POOL_ROI = "POOL_ROI"


@dataclass(frozen=True, slots=True)
class SceneFilter:
    """Per-window configuration of the #204 suppression.

    Attributes:
        ball: World-static and selection thresholds.
        water: Water-mask thresholds; ``None`` disables every water test.
        pool_roi: Normalized pool polygon that replaces the color mask when given.
    """

    ball: BallFilterSpec
    water: WaterMaskSpec | None = None
    pool_roi: tuple[Point, ...] | None = None


# --- Camera motion ---------------------------------------------------------------------------


def affine_from_matrix(matrix: np.ndarray | None) -> Affine | None:
    """Convert an OpenCV 2x3 warp to an :data:`Affine` tuple (``None`` stays ``None``)."""
    if matrix is None:
        return None
    flat = [float(value) for value in np.asarray(matrix, dtype=np.float64).reshape(-1)[:6]]
    return flat[0], flat[1], flat[2], flat[3], flat[4], flat[5]


def compose(outer: Affine, inner: Affine) -> Affine:
    """Return ``outer`` after ``inner`` (apply ``inner`` first)."""
    a1, b1, t1, c1, d1, u1 = outer
    a2, b2, t2, c2, d2, u2 = inner
    return (
        a1 * a2 + b1 * c2,
        a1 * b2 + b1 * d2,
        a1 * t2 + b1 * u2 + t1,
        c1 * a2 + d1 * c2,
        c1 * b2 + d1 * d2,
        c1 * t2 + d1 * u2 + u1,
    )


def invert(warp: Affine) -> Affine | None:
    """Inverse affine, or ``None`` for a degenerate warp."""
    a, b, tx, c, d, ty = warp
    det = a * d - b * c
    if abs(det) < _MIN_DETERMINANT:
        return None
    ia, ib, ic, id_ = d / det, -b / det, -c / det, a / det
    return ia, ib, -(ia * tx + ib * ty), ic, id_, -(ic * tx + id_ * ty)


def apply(warp: Affine, point: Point) -> Point:
    """Map ``point`` through ``warp``."""
    a, b, tx, c, d, ty = warp
    x, y = point
    return a * x + b * y + tx, c * x + d * y + ty


@dataclass(frozen=True, slots=True)
class FrameWarp:
    """Camera-motion warp of one window frame, in native pixels.

    Attributes:
        warp: Maps the previous processed frame onto this one; ``None`` on the first frame or
            when global motion could not be estimated.
    """

    frame_index: int
    video_time_sec: float
    warp: Affine | None = None


def reference_transforms(frame_warps: Sequence[FrameWarp]) -> dict[int, Affine]:
    """Map every frame's pixels into the coordinates of the window's first frame.

    Args:
        frame_warps: Warps in processing order. A missing or degenerate warp counts as no
            camera motion, as in the tracker's own prediction.
    """
    to_frame = IDENTITY
    transforms: dict[int, Affine] = {}
    for frame_warp in frame_warps:
        warp = frame_warp.warp
        if warp is not None and invert(warp) is not None:
            to_frame = compose(warp, to_frame)
        transforms[frame_warp.frame_index] = invert(to_frame) or IDENTITY
    return transforms


# --- Water mask ------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class WaterMask:
    """Boolean water mask of one window at mask resolution, queried with native-pixel boxes."""

    mask: np.ndarray
    native_width: int
    native_height: int
    source: WaterMaskSource

    @property
    def coverage(self) -> float:
        """Water share of the frame."""
        return float(self.mask.mean()) if self.mask.size else 0.0

    def region_share(self, box: BBox) -> float:
        """Water share of a native-pixel box, clipped to the frame (0.0 outside it)."""
        x1, y1, x2, y2 = self._to_mask(box)
        if x2 <= x1 or y2 <= y1:
            return 0.0
        return float(self.mask[y1:y2, x1:x2].mean())

    def ring_share(self, box: BBox, scale: float) -> float:
        """Water share of the ring between ``box`` and ``box`` grown by ``scale`` box sizes."""
        x1, y1, x2, y2 = box
        dx, dy = (x2 - x1) * scale, (y2 - y1) * scale
        outer = self._to_mask((x1 - dx, y1 - dy, x2 + dx, y2 + dy))
        inner = self._to_mask(box)
        outer_area, outer_water = _area_and_water(self.mask, outer)
        inner_area, inner_water = _area_and_water(self.mask, inner)
        ring_area = outer_area - inner_area
        return (outer_water - inner_water) / ring_area if ring_area > 0 else 0.0

    def bottom_band_share(self, box: BBox, fraction: float) -> float:
        """Water share of the bottom ``fraction`` of a box (where a player meets the water)."""
        x1, y1, x2, y2 = box
        return self.region_share((x1, y2 - (y2 - y1) * fraction, x2, y2))

    def outline(self) -> list[np.ndarray]:
        """Outer contours of the mask in native pixels, for debug overlays."""
        contours, _ = cv2.findContours(
            self.mask.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE
        )
        sx, sy = self._scale()
        return [
            np.round(contour.astype(np.float64) / np.array([sx, sy])).astype(np.int32)
            for contour in contours
        ]

    def _scale(self) -> tuple[float, float]:
        height, width = self.mask.shape[:2]
        return width / float(self.native_width), height / float(self.native_height)

    def _to_mask(self, box: BBox) -> tuple[int, int, int, int]:
        sx, sy = self._scale()
        height, width = self.mask.shape[:2]
        # Outward rounding: a box thinner than one mask pixel still covers that pixel.
        x1 = min(width, max(0, floor(box[0] * sx)))
        y1 = min(height, max(0, floor(box[1] * sy)))
        x2 = min(width, max(0, ceil(box[2] * sx)))
        y2 = min(height, max(0, ceil(box[3] * sy)))
        return x1, y1, max(x1, x2), max(y1, y2)


def _area_and_water(mask: np.ndarray, region: tuple[int, int, int, int]) -> tuple[int, float]:
    x1, y1, x2, y2 = region
    area = (x2 - x1) * (y2 - y1)
    return area, float(mask[y1:y2, x1:x2].sum()) if area > 0 else 0.0


def build_water_mask(
    frames: Sequence[ExtractedFrame],
    spec: WaterMaskSpec | None,
    pool_roi: Sequence[Point] | None = None,
) -> WaterMask | None:
    """Water mask of a window, or ``None`` when no reliable one exists.

    A pool polygon takes precedence over the color mask. A color mask covering less than
    ``spec.min_coverage`` of the frame (another venue, unusual lighting) is unreliable and is
    not used, so every water test then keeps its detection.
    """
    if spec is None or not frames:
        return None
    first = frames[0]
    shape = _mask_shape(first.image_bgr, spec.mask_width)
    if pool_roi is not None and len(pool_roi) >= _MIN_POLYGON_POINTS:
        return WaterMask(
            _polygon_mask(pool_roi, shape),
            first.native_width,
            first.native_height,
            WaterMaskSource.POOL_ROI,
        )
    water = WaterMask(
        _window_color_mask([frame.image_bgr for frame in frames], shape, spec),
        first.native_width,
        first.native_height,
        WaterMaskSource.FRAMES,
    )
    return water if water.coverage >= spec.min_coverage else None


def _mask_shape(image: np.ndarray, mask_width: int) -> tuple[int, int]:
    height, width = image.shape[:2]
    target_width = max(1, min(mask_width, width))
    return max(1, int(round(height * target_width / float(width)))), target_width


def _polygon_mask(pool_roi: Sequence[Point], shape: tuple[int, int]) -> np.ndarray:
    height, width = shape
    points = np.array([[x * width, y * height] for x, y in pool_roi], dtype=np.float64)
    mask = np.zeros(shape, dtype=np.uint8)
    cv2.fillPoly(mask, [np.round(points).astype(np.int32)], 1)
    return mask.astype(bool)


def _window_color_mask(
    images: Sequence[np.ndarray], shape: tuple[int, int], spec: WaterMaskSpec
) -> np.ndarray:
    """Majority vote of the per-frame water colors, seeded, cleaned and hull-filled."""
    strong_votes = np.zeros(shape, dtype=np.int32)
    weak_votes = np.zeros(shape, dtype=np.int32)
    for image in images:
        strong, weak = _frame_color_masks(image, shape, spec)
        strong_votes += strong
        weak_votes += weak
    needed = spec.vote_share * len(images)
    strong_mask = strong_votes >= needed
    weak_mask = (weak_votes >= needed) | strong_mask
    seeded = _seeded_components(weak_mask, strong_mask)
    return _pool_hulls(_clean(seeded, spec), spec)


def _frame_color_masks(
    image: np.ndarray, shape: tuple[int, int], spec: WaterMaskSpec
) -> tuple[np.ndarray, np.ndarray]:
    height, width = shape
    small = cv2.resize(image, (width, height), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    upper = (spec.hue_max, _HSV_CHANNEL_MAX, spec.value_max)
    strong = cv2.inRange(hsv, (spec.hue_min, spec.strong_saturation_min, spec.value_min), upper)
    weak = cv2.inRange(hsv, (spec.hue_min, spec.weak_saturation_min, spec.value_min), upper)
    return strong > 0, weak > 0


def _seeded_components(weak: np.ndarray, strong: np.ndarray) -> np.ndarray:
    """Weak-water components that contain at least one strong-water pixel."""
    _, labels = cv2.connectedComponents(weak.astype(np.uint8), connectivity=8)
    seeds = np.unique(labels[strong])
    return np.isin(labels, seeds[seeds > 0])


def _clean(mask: np.ndarray, spec: WaterMaskSpec) -> np.ndarray:
    opened = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_OPEN, _kernel(spec.open_kernel_px))
    return cv2.morphologyEx(opened, cv2.MORPH_CLOSE, _kernel(spec.close_kernel_px))


def _kernel(side: int) -> np.ndarray:
    return cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (max(1, side), max(1, side)))


def _pool_hulls(mask: np.ndarray, spec: WaterMaskSpec) -> np.ndarray:
    """Convex hulls of the components large enough and low enough to be pool water."""
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
    height = mask.shape[0]
    pool = np.zeros_like(mask, dtype=np.uint8)
    for label in range(1, count):
        area = stats[label, cv2.CC_STAT_AREA]
        bottom = stats[label, cv2.CC_STAT_TOP] + stats[label, cv2.CC_STAT_HEIGHT]
        if area < spec.min_component_share * mask.size:
            continue
        if bottom < spec.min_component_bottom * height:
            continue
        points = cv2.findNonZero((labels == label).astype(np.uint8))
        cv2.fillConvexPoly(pool, cv2.convexHull(points), 1)
    return pool.astype(bool)


def ball_in_water(water: WaterMask | None, box: BBox, spec: WaterMaskSpec | None) -> bool | None:
    """Whether a ball box is surrounded by water; ``None`` when there is no usable mask."""
    if water is None or spec is None:
        return None
    return water.ring_share(box, spec.ball_ring_scale) >= spec.ball_min_water_share


def player_in_water(water: WaterMask | None, box: BBox, spec: WaterMaskSpec | None) -> bool:
    """Whether a player box stands in the water; always ``True`` without a usable mask."""
    if water is None or spec is None:
        return True
    share = water.bottom_band_share(box, spec.player_band_fraction)
    return share >= spec.player_min_water_share


# --- Ball candidates -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BallSighting:
    """One ball candidate of one frame, in native pixels.

    Attributes:
        in_water: Ring water test result; ``None`` when the window has no usable water mask.
    """

    frame_index: int
    video_time_sec: float
    bbox: BBox
    confidence: float
    in_water: bool | None = None

    @property
    def size(self) -> float:
        return max(1.0, self.bbox[2] - self.bbox[0], self.bbox[3] - self.bbox[1])


def static_reject_reasons(
    sightings: Sequence[BallSighting],
    to_reference: Mapping[int, Affine],
    spec: BallFilterSpec,
) -> list[RejectReason | None]:
    """World-static verdict of every sighting (``None`` keeps it).

    Positions are compared in the window's reference frame. A sighting is ``WORLD_STATIC`` when
    its world position is seen on ``static_min_frames`` distinct frames, or on two frames at
    least ``static_min_span_sec`` apart. Outside the water, ``outside_water_min_frames``
    distinct frames already make it ``OUTSIDE_WATER``.
    """
    centers = [_reference_center(sighting, to_reference) for sighting in sightings]
    return [_static_reason(index, sightings, centers, spec) for index in range(len(sightings))]


def _reference_center(sighting: BallSighting, to_reference: Mapping[int, Affine]) -> Point:
    x1, y1, x2, y2 = sighting.bbox
    warp = to_reference.get(sighting.frame_index, IDENTITY)
    return apply(warp, ((x1 + x2) * 0.5, (y1 + y2) * 0.5))


def _static_reason(
    index: int,
    sightings: Sequence[BallSighting],
    centers: Sequence[Point],
    spec: BallFilterSpec,
) -> RejectReason | None:
    sighting = sightings[index]
    radius = spec.static_radius_box_sizes * sighting.size
    cx, cy = centers[index]
    same_place = [
        other
        for other, (ox, oy) in zip(sightings, centers, strict=True)
        if hypot(ox - cx, oy - cy) <= radius
    ]
    frames = {other.frame_index for other in same_place}
    times = [other.video_time_sec for other in same_place]
    span = max(times) - min(times)
    if len(frames) >= spec.static_min_frames or (
        len(frames) >= 2 and span >= spec.static_min_span_sec
    ):
        return RejectReason.WORLD_STATIC
    if sighting.in_water is False and len(frames) >= spec.outside_water_min_frames:
        return RejectReason.OUTSIDE_WATER
    return None


@dataclass(frozen=True, slots=True)
class _AcceptedBall:
    center: Point
    time_sec: float


def select_balls(
    sightings: Sequence[BallSighting],
    reasons: Sequence[RejectReason | None],
    to_reference: Mapping[int, Affine],
    *,
    spec: BallFilterSpec,
    diagonal: float,
    max_per_frame: int,
) -> list[RejectReason | None]:
    """Keep up to ``max_per_frame`` unrejected candidates per frame; mark the rest.

    Frames are visited in time order. A candidate scores its confidence times its consistency
    with the previous accepted ball (see :func:`_consistency`), times
    ``outside_water_rank_factor`` when its ring is not water. Ties go to the higher
    confidence, then to the box, so the result never depends on detection order.
    """
    result = list(reasons)
    centers = [_reference_center(sighting, to_reference) for sighting in sightings]
    previous: _AcceptedBall | None = None
    for frame_index in _frames_in_time_order(sightings):
        eligible = [
            index
            for index, sighting in enumerate(sightings)
            if sighting.frame_index == frame_index and result[index] is None
        ]
        keys = {
            index: _rank_key(sightings[index], centers[index], previous, spec, diagonal)
            for index in eligible
        }
        ranked = sorted(eligible, key=keys.__getitem__)
        for rank, index in enumerate(ranked):
            if rank >= max_per_frame:
                result[index] = RejectReason.NOT_SELECTED
        if ranked and max_per_frame > 0:
            best = ranked[0]
            previous = _AcceptedBall(centers[best], sightings[best].video_time_sec)
    return result


def _frames_in_time_order(sightings: Sequence[BallSighting]) -> list[int]:
    first_time: dict[int, float] = {}
    for sighting in sightings:
        first_time.setdefault(sighting.frame_index, sighting.video_time_sec)
    return sorted(first_time, key=lambda frame_index: (first_time[frame_index], frame_index))


def _rank_key(
    sighting: BallSighting,
    center: Point,
    previous: _AcceptedBall | None,
    spec: BallFilterSpec,
    diagonal: float,
) -> tuple[float, float, BBox]:
    factor = _consistency(center, sighting.video_time_sec, previous, spec, diagonal)
    if sighting.in_water is False:
        factor *= spec.outside_water_rank_factor
    return -sighting.confidence * factor, -sighting.confidence, sighting.bbox


def _consistency(
    center: Point,
    time_sec: float,
    previous: _AcceptedBall | None,
    spec: BallFilterSpec,
    diagonal: float,
) -> float:
    """Temporal consistency factor in ``[consistency_floor, 1]``.

    1.0 without a recent accepted ball. Otherwise it falls linearly from 1.0 at the previous
    ball's position to the floor at the distance a ball covers at
    ``max_ball_speed_diagonals_per_sec`` in the elapsed time.
    """
    if previous is None:
        return 1.0
    elapsed = time_sec - previous.time_sec
    if elapsed <= 0.0 or elapsed > spec.consistency_max_gap_sec:
        return 1.0
    reach = spec.max_ball_speed_diagonals_per_sec * max(1.0, diagonal) * elapsed
    distance = hypot(center[0] - previous.center[0], center[1] - previous.center[1])
    closeness = max(0.0, 1.0 - distance / reach)
    return spec.consistency_floor + (1.0 - spec.consistency_floor) * closeness


def filter_ball_sightings(
    sightings: Sequence[BallSighting],
    frame_warps: Sequence[FrameWarp],
    *,
    spec: BallFilterSpec,
    diagonal: float,
    max_per_frame: int,
) -> list[RejectReason | None]:
    """World-static suppression followed by temporal selection; ``None`` keeps a sighting."""
    to_reference = reference_transforms(frame_warps)
    reasons = static_reject_reasons(sightings, to_reference, spec)
    return select_balls(
        sightings,
        reasons,
        to_reference,
        spec=spec,
        diagonal=diagonal,
        max_per_frame=max_per_frame,
    )
