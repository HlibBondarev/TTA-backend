"""Head-zone color shares with specular glare and local water masked out (#208).

The HSV team vote samples a small zone at the top of the player box. In real footage that zone
also holds water, and water reads as a cap color: shaded water as navy, bright ripples as white.
Before the shares are computed, two kinds of pixel are therefore ignored:

* specular glare (bright, unsaturated) while it is only a highlight of the zone, and
* pixels close to the *local* water color, measured on a ring around the player box with the
  #204 water color test.

The thresholds come from :class:`~video_analyzer.sport.profile.CapColorVoteSpec`; without a
water spec (a sport not played in water) only glare is masked.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import cv2
import numpy as np

from video_analyzer.pass2.color_constants import MIN_ZONE_SIDE_PX, NAMED_COLOR_HSV_RANGES

if TYPE_CHECKING:
    from video_analyzer.pass2.tracker import BBox
    from video_analyzer.sport.profile import CapColorVoteSpec, WaterMaskSpec

_HUE, _SATURATION, _VALUE = 0, 1, 2


@dataclass(frozen=True, slots=True)
class ZoneColorSample:
    """Color shares of one head zone after masking, plus what the masks removed.

    Attributes:
        shares: Share of the *kept* pixels per color name; empty when too few pixels are left.
        specular_share: Share of the zone pixels masked as glare.
        water_share: Share of the zone pixels masked as water.
    """

    shares: dict[str, float] = field(default_factory=dict)
    specular_share: float = 0.0
    water_share: float = 0.0


@dataclass(frozen=True, slots=True)
class _PixelBox:
    """Integer pixel box clipped to a frame."""

    x1: int
    y1: int
    x2: int
    y2: int

    @classmethod
    def clipped(cls, box: BBox, width: int, height: int) -> _PixelBox:
        return cls(
            max(0, int(round(box[0]))),
            max(0, int(round(box[1]))),
            min(width, int(round(box[2]))),
            min(height, int(round(box[3]))),
        )

    @property
    def is_samplable(self) -> bool:
        return self.x2 - self.x1 >= MIN_ZONE_SIDE_PX and self.y2 - self.y1 >= MIN_ZONE_SIDE_PX

    def crop(self, image: np.ndarray) -> np.ndarray:
        return image[self.y1 : self.y2, self.x1 : self.x2]


def masked_zone_color_shares(
    frame_bgr: np.ndarray,
    zone: BBox,
    player_box: BBox,
    color_names: list[str],
    vote: CapColorVoteSpec,
    water: WaterMaskSpec | None,
) -> ZoneColorSample | None:
    """Return the color shares of ``zone`` over its pixels that are neither glare nor water.

    Args:
        frame_bgr: Decoded native frame in BGR order.
        zone: Head/cap zone sampled for color, in the frame's pixel coordinates.
        player_box: Detector box of the player; the water reference ring surrounds it.
        color_names: Canonical color names present in ``NAMED_COLOR_HSV_RANGES``.
        vote: Glare and water thresholds of the sport profile.
        water: #204 water color test; ``None`` masks glare only.

    Returns:
        ``None`` when the zone is too small or off-frame; otherwise a sample whose ``shares``
        are empty when fewer than ``vote.min_kept_pixel_share`` of the pixels were kept.
    """
    height, width = frame_bgr.shape[:2]
    box = _PixelBox.clipped(zone, width, height)
    if not box.is_samplable:
        return None
    hsv = cv2.cvtColor(box.crop(frame_bgr), cv2.COLOR_BGR2HSV)
    specular = _specular_pixels(hsv, vote)
    water_pixels = _water_pixels(frame_bgr, hsv, player_box, vote, water)
    keep = ~(specular | water_pixels)
    total = float(keep.size)
    kept = int(np.count_nonzero(keep))
    sample = ZoneColorSample(
        specular_share=float(np.count_nonzero(specular)) / total,
        water_share=float(np.count_nonzero(water_pixels & ~specular)) / total,
    )
    if kept == 0 or kept < vote.min_kept_pixel_share * total:
        return sample
    shares = {name: _kept_color_count(hsv, name, keep) / kept for name in color_names}
    return ZoneColorSample(shares, sample.specular_share, sample.water_share)


def _specular_pixels(hsv: np.ndarray, vote: CapColorVoteSpec) -> np.ndarray:
    """Glare highlights; none when the bright pixels fill too much of the zone to be glare."""
    bright = (hsv[..., _VALUE] >= vote.specular_value_min) & (
        hsv[..., _SATURATION] <= vote.specular_saturation_max
    )
    if np.count_nonzero(bright) > vote.specular_max_zone_share * bright.size:
        return np.zeros_like(bright)
    return bright


def _kept_color_count(hsv: np.ndarray, color_name: str, keep: np.ndarray) -> int:
    mask = np.zeros(hsv.shape[:2], dtype=bool)
    for rng in NAMED_COLOR_HSV_RANGES[color_name]:
        lower = np.array([rng.hue_min, rng.sat_min, rng.val_min], dtype=np.uint8)
        upper = np.array([rng.hue_max, rng.sat_max, rng.val_max], dtype=np.uint8)
        mask |= cv2.inRange(hsv, lower, upper) > 0
    return int(np.count_nonzero(mask & keep))


def _water_pixels(
    frame_bgr: np.ndarray,
    zone_hsv: np.ndarray,
    player_box: BBox,
    vote: CapColorVoteSpec,
    water: WaterMaskSpec | None,
) -> np.ndarray:
    """Zone pixels within the vote tolerances of the local water color (none without one)."""
    reference = local_water_reference(frame_bgr, player_box, vote, water)
    if reference is None:
        return np.zeros(zone_hsv.shape[:2], dtype=bool)
    pixels = zone_hsv.astype(np.int16)
    tolerances = (vote.water_hue_tolerance, vote.water_saturation_tolerance)
    tolerances += (vote.water_value_tolerance,)
    near = np.ones(zone_hsv.shape[:2], dtype=bool)
    for channel, tolerance in enumerate(tolerances):
        near &= np.abs(pixels[..., channel] - int(reference[channel])) <= tolerance
    return near


def local_water_reference(
    frame_bgr: np.ndarray,
    player_box: BBox,
    vote: CapColorVoteSpec,
    water: WaterMaskSpec | None,
) -> tuple[int, int, int] | None:
    """Median HSV of the water pixels on a ring around ``player_box``.

    Ring pixels count as water by the #204 water color test. Returns ``None`` without a water
    spec, or when fewer than ``vote.water_ring_min_share`` of the ring pixels are water (the
    player is out of the water, or the venue's water does not match the spec).
    """
    if water is None:
        return None
    ring = _ring_pixels(frame_bgr, player_box, vote.water_ring_scale)
    if ring.size == 0:
        return None
    candidates = ring[_is_water_color(ring, water)]
    if len(candidates) < vote.water_ring_min_share * len(ring):
        return None
    median = np.median(candidates, axis=0)
    return int(median[_HUE]), int(median[_SATURATION]), int(median[_VALUE])


def _ring_pixels(frame_bgr: np.ndarray, player_box: BBox, scale: float) -> np.ndarray:
    """HSV pixels (N x 3) of the box grown by ``scale`` box sizes per side, minus the box."""
    height, width = frame_bgr.shape[:2]
    x1, y1, x2, y2 = player_box
    dx, dy = (x2 - x1) * scale, (y2 - y1) * scale
    outer = _PixelBox.clipped((x1 - dx, y1 - dy, x2 + dx, y2 + dy), width, height)
    if outer.x2 <= outer.x1 or outer.y2 <= outer.y1:
        return np.empty((0, 3), dtype=np.uint8)
    hsv = cv2.cvtColor(outer.crop(frame_bgr), cv2.COLOR_BGR2HSV)
    inside = np.zeros(hsv.shape[:2], dtype=bool)
    inner = _PixelBox.clipped(player_box, width, height)
    inside[
        max(0, inner.y1 - outer.y1) : max(0, inner.y2 - outer.y1),
        max(0, inner.x1 - outer.x1) : max(0, inner.x2 - outer.x1),
    ] = True
    return hsv[~inside]


def _is_water_color(pixels: np.ndarray, water: WaterMaskSpec) -> np.ndarray:
    hue, saturation, value = pixels[:, _HUE], pixels[:, _SATURATION], pixels[:, _VALUE]
    return (
        (hue >= water.hue_min)
        & (hue <= water.hue_max)
        & (saturation >= water.weak_saturation_min)
        & (value >= water.value_min)
        & (value <= water.value_max)
    )
