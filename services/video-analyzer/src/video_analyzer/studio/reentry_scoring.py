"""Scores how much happens in a part of the picture compared with the whole picture.

Nothing here knows a sport or a file. A moving camera changes every part of the picture at once, a
player who enters a zone only changes that zone. So the change of a zone only counts as far as the
rest of the picture stays the same.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

import cv2
import numpy as np

# Frames are compared at this width: fast, and the fine ripples of the water disappear.
_WORK_WIDTH = 320
_BLUR_SIZE = (3, 3)
# Gray levels by which a point has to change to count. Waves stay below it, a cap does not.
_CLEAR_CHANGE = 30.0

# The camera moves if even the calmest tiles of a grid change, because water and players never
# cover everything. Their change is measured against the differences between points of the same
# tile that are some pixels apart. So a moving pattern counts about 1, whether it is strong or
# faint. Tiles with hardly any pattern cannot tell anything.
_GRID = (8, 5)
_PATTERN_STEP_PX = 8
_MIN_PATTERN = 3.0
_MIN_PATTERNED_SHARE = 0.25
_CALM_QUANTILE = 0.1
_CAMERA_MOVES = 0.5

# A player who stays becomes a part of the background after about this time.
_BACKGROUND_SEC = 20.0
_MOTION_WEIGHT = 0.5
_INTRUSION_WEIGHT = 0.5

# The activity must rise this far above its usual level; see ``activity_threshold``.
_MAX_DEVIATIONS, _MIN_DEVIATIONS = 6.0, 2.0
_MAX_RISE, _MIN_RISE = 0.12, 0.03
# Share of that rise by which the activity must fall between two moments of it.
_MIN_PROMINENCE = 0.5
# Turns the median absolute deviation into the standard deviation of normal noise.
_MAD_TO_SIGMA = 1.4826

Box = tuple[float, float, float, float]
"""``(x, y, width, height)`` as fractions of the frame."""
_Region = tuple[slice, slice]


@dataclass(frozen=True, slots=True)
class ActivityPeak:
    """A moment of high activity, as indices of the samples.

    Attributes:
        index: Sample with the highest activity.
        first: First sample of the same activity.
        last: Last sample of the same activity.
        score: 0.5 at the threshold, towards 1 far above it.
    """

    index: int
    first: int
    last: int
    score: float


class ZoneActivityMeter:
    """Compares every frame with the one before it and with a slowly changing background."""

    def __init__(self, zones: Sequence[Box], sample_fps: float) -> None:
        """Create the meter.

        Args:
            zones: Parts of the picture to watch.
            sample_fps: Frames per second that :meth:`measure` gets.
        """
        self._zones = list(zones)
        self._background_rate = 1.0 - math.exp(-1.0 / (sample_fps * _BACKGROUND_SEC))
        self._previous: np.ndarray | None = None
        self._background = np.zeros((1, 1), dtype=np.float32)

    def reset(self) -> None:
        """Forget everything seen so far, because the next frame shows another scene."""
        self._previous = None

    def measure(self, frame_bgr: np.ndarray) -> list[float]:
        """Return how much more every zone changes than the rest of the picture.

        Returns:
            One number per zone. All of them are NaN if the frame cannot be compared, because it
            is the first one or the camera moves.
        """
        picture = _simplified(frame_bgr)
        previous, self._previous = self._previous, picture
        camera = 1.0
        if previous is not None and previous.shape == picture.shape:
            moved = cv2.absdiff(picture, previous)
            camera = camera_motion(moved, picture) / _CAMERA_MOVES
        if camera >= 1.0:
            # Nothing can be compared, and the background lies elsewhere in the picture now.
            self._background = picture.copy()
            return [math.nan] * len(self._zones)
        intruded = cv2.absdiff(picture, self._background)
        cv2.accumulateWeighted(picture, self._background, self._background_rate)
        motion = _excess_changes(moved, self._zones)
        intrusion = _excess_changes(intruded, self._zones)
        return [
            (1.0 - camera) * (_MOTION_WEIGHT * moving + _INTRUSION_WEIGHT * new)
            for moving, new in zip(motion, intrusion, strict=True)
        ]


def _simplified(frame_bgr: np.ndarray) -> np.ndarray:
    """Return a small gray picture without the noise of the compression."""
    height, width = frame_bgr.shape[:2]
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    if width > _WORK_WIDTH:
        size = (_WORK_WIDTH, max(1, round(height * _WORK_WIDTH / width)))
        gray = cv2.resize(gray, size, interpolation=cv2.INTER_AREA)
    return cv2.GaussianBlur(gray, _BLUR_SIZE, 0).astype(np.float32)


def _excess_changes(difference: np.ndarray, zones: Iterable[Box]) -> list[float]:
    """Return how much more of every zone has clearly changed than of a typical tile.

    A typical tile stands for the whole picture: play only changes the few tiles where it is. The
    square root lets a player count who only covers a small part of a zone.
    """
    changed = (difference > _CLEAR_CHANGE).astype(np.float32)
    tiles = cv2.resize(changed, _GRID, interpolation=cv2.INTER_AREA)
    usual = math.sqrt(float(np.median(tiles)))
    return [
        math.sqrt(float(changed[_pixels(zone, changed.shape)].mean())) - usual for zone in zones
    ]


def _pixels(box: Box, shape: tuple[int, ...]) -> _Region:
    """Return the pixels of a box, at least one."""
    x, y, width, height = box
    rows, columns = shape[0], shape[1]
    top, left = min(rows - 1, int(y * rows)), min(columns - 1, int(x * columns))
    bottom, right = round((y + height) * rows), round((x + width) * columns)
    return slice(top, max(top + 1, bottom)), slice(left, max(left + 1, right))


def camera_motion(moved: np.ndarray, picture: np.ndarray) -> float:
    """Return how much the calmest parts of the picture change: about 1 when the camera moves.

    Args:
        moved: Absolute difference of two pictures.
        picture: The later one of them.
    """
    step = min(_PATTERN_STEP_PX, picture.shape[1] // 2)
    pattern = cv2.absdiff(picture[:, step:], picture[:, :-step])
    tiles = cv2.resize(pattern, _GRID, interpolation=cv2.INTER_AREA)
    has_pattern = tiles >= _MIN_PATTERN
    if has_pattern.mean() < _MIN_PATTERNED_SHARE:
        return 0.0
    changes = cv2.resize(moved, _GRID, interpolation=cv2.INTER_AREA)[has_pattern]
    return float(np.quantile(changes / tiles[has_pattern], _CALM_QUANTILE))


# --------------------------------------------------------------------- peaks of a series


def smoothed(values: np.ndarray, width: int) -> np.ndarray:
    """Return the mean of every sample and its neighbors; missing samples (NaN) stay missing.

    Args:
        values: Activity of one zone.
        width: Number of samples to average; an even one is raised to the next odd one.
    """
    kernel = np.ones(2 * (width // 2) + 1)
    known = ~np.isnan(values)
    if kernel.size == 1 or not known.any():
        return values.copy()
    reach = kernel.size // 2
    sums = np.convolve(np.where(known, values, 0.0), kernel)[reach : reach + values.size]
    counts = np.convolve(known.astype(float), kernel)[reach : reach + values.size]
    return np.where(known, sums / np.maximum(counts, 1.0), np.nan)


def activity_threshold(values: np.ndarray, sensitivity: float) -> tuple[float, float]:
    """Return the usual activity of a zone and the level from which it is remarkable.

    The level adapts to the zone: waves let some zones change all the time.

    Args:
        values: Activity of one zone, without missing samples.
        sensitivity: From 0 (only the clearest activity) to 1 (the faintest one).
    """
    usual = float(np.median(values))
    sigma = _MAD_TO_SIGMA * float(np.median(np.abs(values - usual)))
    deviations = _between(_MAX_DEVIATIONS, _MIN_DEVIATIONS, sensitivity)
    return usual, usual + max(deviations * sigma, _between(_MAX_RISE, _MIN_RISE, sensitivity))


def _between(first: float, second: float, share: float) -> float:
    return first + (second - first) * share


def find_peaks(values: np.ndarray, sensitivity: float) -> Iterator[ActivityPeak]:
    """Yield every remarkable local maximum of a series, in time order.

    A zone may stay busy between two of them, but the activity has to fall and rise again.

    Args:
        values: Smoothed activity of one zone; missing samples are NaN.
        sensitivity: See :func:`activity_threshold`.
    """
    known = values[~np.isnan(values)]
    if known.size == 0:
        return
    usual, threshold = activity_threshold(known, sensitivity)
    # A missing sample ends an activity like a low one.
    levels = np.where(np.isnan(values), -np.inf, values)
    for first, last in _runs(levels > threshold):
        run = levels[first : last + 1]
        for offset in _local_maxima(run, _MIN_PROMINENCE * (threshold - usual)):
            rise = float(run[offset]) - usual
            score = rise / (rise + threshold - usual)
            yield ActivityPeak(first + offset, first, last, score)


def _local_maxima(run: np.ndarray, min_prominence: float) -> list[int]:
    """Return the maxima that are not just a ripple on the side of a higher one."""
    padded = np.concatenate(([-np.inf], run, [-np.inf]))
    # Of equal neighbors only the first one is the maximum.
    candidates = np.flatnonzero((run > padded[:-2]) & (run >= padded[2:]))
    return [int(index) for index in candidates if _prominence(run, index) >= min_prominence]


def _prominence(run: np.ndarray, index: int) -> float:
    """Return how far the activity falls on the way from a maximum to a higher one."""
    height = run[index]
    lowest = [-np.inf]
    for side in (run[index::-1], run[index:]):
        higher = np.flatnonzero(side > height)
        if higher.size:
            lowest.append(side[: higher[0]].min())
    return float(height - max(lowest))


def _runs(flags: np.ndarray) -> Iterable[tuple[int, int]]:
    """Return the first and the last index of every run of set flags."""
    edges = np.flatnonzero(np.diff(np.concatenate(([False], flags, [False])).astype(np.int8)))
    return [(int(start), int(end) - 1) for start, end in edges.reshape(-1, 2)]
