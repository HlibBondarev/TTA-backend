"""Offline crop-quality filter over a saved ``event_NNN_crops.jpg`` contact sheet (#209).

The live selector (``pass2/crop_selector.py``) writes 256x256 tiles in up to three columns,
pads empty space with ``(24, 24, 24)`` and stamps a ``#N`` badge into the top-left
``0..62, 0..30`` of each tile. This module slices such a sheet back into tiles *without the
video*, scores every tile, drops the ones below a quality floor, keeps the sharpest few and
re-packs them into a freshly numbered ``#1..#M`` sheet that the cap resolver can read.

Tile quality comes from two sources:

* **Height**: when the event's ``pass2.json`` carries ``frameEvidence`` and a matched track, the
  native cap-crop height is recomputed with ``compute_cap_crop_box`` (the same box the live
  selector cut). Otherwise the height of the non-padding content inside the tile is the proxy.
* **Sharpness**: the Laplacian variance of the tile content, excluding the ``#N`` badge.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from video_analyzer.pass2.crop_selector import CropCandidate, CropSelector
from video_analyzer.pass2.tracker import compute_cap_crop_box
from video_analyzer.sport.profile import WATER_POLO_CAP_ZONE_GEOMETRY, CapZoneGeometry

TILE_SIZE = 256
PADDING_VALUE = 24
_PADDING_TOLERANCE = 12
"""Allowed deviation from the padding value (JPEG noise) before a pixel counts as content."""
_EDGE_MARGIN = 4
"""Pixels ignored along every tile edge: JPEG chroma smoothing leaks a neighbor's content there."""
_EMPTY_CELL_MAX_SHARE = 0.01
"""A grid cell with a smaller share of non-padding pixels is empty (a real tile has its badge)."""
_BADGE_GUARD_ROWS = 40
_BADGE_GUARD_COLS = 72
"""Top-left corner ignored when measuring content.

The live selector fills ``(0, 0)..(62, 30)`` inclusive with the badge; the guard rounds that up
to whole 8x8 JPEG blocks so compression ringing around the badge edge is not read as content.
"""
_JPEG_QUALITY = 95
_STATUS_SELECTED = "selected"
_BOX_VALUES = 4


@dataclass(frozen=True, slots=True)
class CropQualityFilter:
    """Quality floor and tile budget of one benchmark variant.

    Attributes:
        min_native_height_px: Tiles whose cap crop is shorter than this are dropped.
        min_sharpness: Tiles whose Laplacian variance is lower than this are dropped.
        max_tiles: Only this many of the sharpest surviving tiles are kept.
    """

    min_native_height_px: int
    min_sharpness: float
    max_tiles: int

    def __post_init__(self) -> None:
        if self.min_native_height_px < 0:
            raise ValueError("min_native_height_px must be non-negative.")
        if self.min_sharpness < 0.0:
            raise ValueError("min_sharpness must be non-negative.")
        if self.max_tiles < 1:
            raise ValueError("max_tiles must be at least 1.")

    def to_dict(self) -> dict[str, float | int]:
        """JSON form used in the benchmark report."""
        return {
            "minNativeHeightPx": self.min_native_height_px,
            "minSharpness": self.min_sharpness,
            "maxTiles": self.max_tiles,
        }


@dataclass(frozen=True, slots=True)
class TileMeasure:
    """Quality measurements of one tile (``tile_number`` is the 1-based ``#N`` badge)."""

    tile_number: int
    content_height_px: int
    native_height_px: float | None
    sharpness: float

    @property
    def height_px(self) -> float:
        """Native cap-crop height when known, else the in-tile content height."""
        if self.native_height_px is not None:
            return self.native_height_px
        return float(self.content_height_px)


@dataclass(frozen=True, slots=True)
class FilterOutcome:
    """Result of filtering one sheet.

    ``sheet_jpeg`` is the re-packed sheet, or ``None`` when no tile survived (the caller then
    abstains locally without calling the API).
    """

    sheet_jpeg: bytes | None
    sheet_bgr: np.ndarray | None
    measures: tuple[TileMeasure, ...]
    kept_tiles: tuple[int, ...]

    @property
    def skipped_by_filter(self) -> bool:
        """True when every tile was dropped."""
        return self.sheet_jpeg is None


def decode_sheet(jpeg_bytes: bytes) -> np.ndarray:
    """Decode saved sheet bytes into a BGR image.

    Raises:
        ValueError: When the bytes are not a decodable image.
    """
    if not jpeg_bytes:
        raise ValueError("the crop sheet is empty.")
    try:
        image = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    except cv2.error as exc:
        raise ValueError(f"the crop sheet is not a decodable image: {exc}") from exc
    if image is None:
        raise ValueError("the crop sheet is not a decodable image.")
    return image


def slice_contact_sheet(sheet_bgr: np.ndarray) -> list[np.ndarray]:
    """Cut a contact sheet into its non-empty ``TILE_SIZE`` tiles, in ``#1..#N`` order.

    Trailing grid cells that only hold padding (a last row that is not full) are skipped.
    """
    height, width = sheet_bgr.shape[:2]
    columns = max(1, width // TILE_SIZE)
    rows = max(1, height // TILE_SIZE)
    tiles = [
        sheet_bgr[row * TILE_SIZE : (row + 1) * TILE_SIZE, col * TILE_SIZE : (col + 1) * TILE_SIZE]
        for row in range(rows)
        for col in range(columns)
    ]
    return [tile for tile in tiles if not _is_padding_only(tile)]


def _content_mask(tile: np.ndarray) -> np.ndarray:
    """Boolean mask of tile pixels that are neither padding, the ``#N`` badge nor leaked edges."""
    mask = _deviating_pixels(tile)
    mask[:_BADGE_GUARD_ROWS, :_BADGE_GUARD_COLS] = False
    mask[:_EDGE_MARGIN] = False
    mask[-_EDGE_MARGIN:] = False
    mask[:, :_EDGE_MARGIN] = False
    mask[:, -_EDGE_MARGIN:] = False
    return mask


def _deviating_pixels(tile: np.ndarray) -> np.ndarray:
    deviation = np.abs(tile.astype(np.int16) - PADDING_VALUE).max(axis=2)
    return deviation > _PADDING_TOLERANCE


def _is_padding_only(tile: np.ndarray) -> bool:
    """True for a grid cell without a tile; a real tile always carries at least its badge."""
    return float(_deviating_pixels(tile).mean()) < _EMPTY_CELL_MAX_SHARE


def _extent(flags: np.ndarray) -> tuple[int, int] | None:
    """First and one-past-last index of the ``True`` flags, snapped to a tile edge when close."""
    indices = np.flatnonzero(flags)
    if indices.size == 0:
        return None
    start, end = int(indices[0]), int(indices[-1]) + 1
    return (
        0 if start <= _EDGE_MARGIN else start,
        TILE_SIZE if end >= TILE_SIZE - _EDGE_MARGIN else end,
    )


def content_height(tile: np.ndarray) -> int:
    """Height in tile pixels of the non-padding content (0 when the tile is empty)."""
    extent = _extent(_content_mask(tile).any(axis=1))
    return 0 if extent is None else extent[1] - extent[0]


def tile_sharpness(tile: np.ndarray) -> float:
    """Laplacian variance of the tile content, excluding padding borders and the badge."""
    mask = _content_mask(tile)
    rows, cols = _extent(mask.any(axis=1)), _extent(mask.any(axis=0))
    if rows is None or cols is None:
        return 0.0
    gray = cv2.cvtColor(tile, cv2.COLOR_BGR2GRAY)
    laplacian = cv2.Laplacian(gray, cv2.CV_64F)
    valid = np.zeros(gray.shape, dtype=bool)
    # Stay one pixel inside the content box: the 3x3 kernel would otherwise read the padding.
    valid[rows[0] + 1 : rows[1] - 1, cols[0] + 1 : cols[1] - 1] = True
    valid[:_BADGE_GUARD_ROWS, :_BADGE_GUARD_COLS] = False
    values = laplacian[valid]
    return float(values.var()) if values.size else 0.0


def native_cap_heights(
    record: Mapping[str, Any] | None,
    tile_count: int,
    geometry: CapZoneGeometry = WATER_POLO_CAP_ZONE_GEOMETRY,
) -> list[float | None]:
    """Native cap-crop height of each tile from ``event_NNN_pass2.json``; ``None`` if unknown.

    The ``status == "selected"`` entries of ``cropObservations`` are the tiles in order. Each
    entry's frame is looked up in the matched track of ``frameEvidence``, and the crop box is
    recomputed with ``compute_cap_crop_box`` and clipped to the frame. The live selector prefers
    a detected cap box that the evidence does not store, so the figure is an upper-zone estimate.
    """
    unknown: list[float | None] = [None] * tile_count
    if not record:
        return unknown
    frames = _selected_frames(record)
    boxes = _matched_track_boxes(record)
    if len(frames) != tile_count or boxes is None:
        return unknown
    frame_height = boxes[1]
    return [_crop_height(boxes[0].get(frame), frame_height, geometry) for frame in frames]


def _selected_frames(record: Mapping[str, Any]) -> list[int]:
    observations = record.get("cropObservations")
    if not isinstance(observations, list):
        return []
    return [
        int(item["frameIndex"])
        for item in observations
        if isinstance(item, dict)
        and item.get("status") == _STATUS_SELECTED
        and isinstance(item.get("frameIndex"), int)
    ]


def _matched_track_boxes(
    record: Mapping[str, Any],
) -> tuple[dict[int, tuple[float, float, float, float]], float | None] | None:
    """Player boxes by frame index of the matched track, plus the frame height, if recorded."""
    matched = record.get("matchedTracklet")
    evidence = record.get("frameEvidence")
    if not isinstance(matched, dict) or not isinstance(evidence, dict):
        return None
    track_id = matched.get("trackId")
    tracks = evidence.get("tracks")
    track = next(
        (
            t
            for t in (tracks if isinstance(tracks, list) else [])
            if isinstance(t, dict) and t.get("trackId") == track_id
        ),
        None,
    )
    if track is None:
        return None
    observations = track.get("observations")
    boxes = _boxes_by_frame(observations if isinstance(observations, list) else [])
    return boxes, _frame_height(evidence.get("frameHeight"))


def _frame_height(value: Any) -> float | None:
    """The recorded frame height as a positive finite float, else ``None`` (no clipping)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        height = float(value)
    except OverflowError:  # an integer too large for a float
        return None
    return height if math.isfinite(height) and height > 0.0 else None


def _boxes_by_frame(
    observations: list[Any],
) -> dict[int, tuple[float, float, float, float]]:
    """Valid player boxes by frame index; malformed samples are skipped (height stays unknown)."""
    boxes: dict[int, tuple[float, float, float, float]] = {}
    for sample in observations:
        box = _as_box(sample.get("bbox")) if isinstance(sample, dict) else None
        frame = sample.get("frameIndex") if isinstance(sample, dict) else None
        if box is not None and isinstance(frame, int) and not isinstance(frame, bool):
            boxes[frame] = box
    return boxes


def _as_box(values: Any) -> tuple[float, float, float, float] | None:
    """Four finite numbers as a box, else ``None``."""
    if not isinstance(values, (list, tuple)) or len(values) != _BOX_VALUES:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values):
        return None
    try:
        x1, y1, x2, y2 = (float(value) for value in values)
    except OverflowError:  # an integer too large for a float
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    return x1, y1, x2, y2


def _crop_height(
    player_box: tuple[float, float, float, float] | None,
    frame_height: float | None,
    geometry: CapZoneGeometry,
) -> float | None:
    if player_box is None:
        return None
    _, top, _, bottom = compute_cap_crop_box(player_box, None, geometry)
    top = max(0.0, top)
    if frame_height is not None:
        bottom = min(frame_height, bottom)
    return max(0.0, bottom - top)


def measure_tiles(
    tiles: list[np.ndarray],
    record: Mapping[str, Any] | None = None,
    geometry: CapZoneGeometry = WATER_POLO_CAP_ZONE_GEOMETRY,
) -> tuple[TileMeasure, ...]:
    """Measure every tile; ``record`` is the optional ``event_NNN_pass2.json`` payload."""
    native = native_cap_heights(record, len(tiles), geometry)
    return tuple(
        TileMeasure(
            tile_number=number,
            content_height_px=content_height(tile),
            native_height_px=native[number - 1],
            sharpness=tile_sharpness(tile),
        )
        for number, tile in enumerate(tiles, start=1)
    )


def select_tiles(
    measures: tuple[TileMeasure, ...], crop_filter: CropQualityFilter
) -> tuple[int, ...]:
    """Tile numbers passing both floors, trimmed to the sharpest ``max_tiles``, in sheet order."""
    passing = [
        m
        for m in measures
        if m.height_px >= crop_filter.min_native_height_px
        and m.sharpness >= crop_filter.min_sharpness
    ]
    sharpest = sorted(passing, key=lambda m: m.sharpness, reverse=True)[: crop_filter.max_tiles]
    return tuple(sorted(m.tile_number for m in sharpest))


def repack_tiles(tiles: list[np.ndarray]) -> tuple[bytes, np.ndarray]:
    """Compose a freshly numbered ``#1..#M`` sheet from whole tiles and JPEG-encode it.

    The old badge is redrawn over by the new one (same rectangle), so the result is the same
    layout the live selector produces.
    """
    candidates = [
        CropCandidate(frame_index=index, video_time_sec=0.0, crop_bgr=tile, sharpness_score=0.0)
        for index, tile in enumerate(tiles)
    ]
    sheet = CropSelector(tile_size=TILE_SIZE).build_contact_sheet(candidates)
    ok, encoded = cv2.imencode(".jpg", sheet, [cv2.IMWRITE_JPEG_QUALITY, _JPEG_QUALITY])
    if not ok:
        raise ValueError("cannot encode the re-packed crop sheet.")
    return encoded.tobytes(), sheet


def apply_crop_filter(
    sheet_bgr: np.ndarray,
    crop_filter: CropQualityFilter,
    record: Mapping[str, Any] | None = None,
    geometry: CapZoneGeometry = WATER_POLO_CAP_ZONE_GEOMETRY,
) -> FilterOutcome:
    """Filter a saved sheet and re-pack the surviving tiles.

    Args:
        sheet_bgr: The decoded ``event_NNN_crops.jpg``.
        crop_filter: Quality floors and tile budget.
        record: Optional ``event_NNN_pass2.json`` payload for native crop heights.
        geometry: Cap-zone geometry of the sport (water polo by default).

    Returns:
        The outcome; ``sheet_jpeg`` is ``None`` when no tile survived.
    """
    tiles = slice_contact_sheet(sheet_bgr)
    measures = measure_tiles(tiles, record, geometry)
    kept = select_tiles(measures, crop_filter)
    if not kept:
        return FilterOutcome(None, None, measures, ())
    jpeg, sheet = repack_tiles([tiles[number - 1] for number in kept])
    return FilterOutcome(jpeg, sheet, measures, kept)
