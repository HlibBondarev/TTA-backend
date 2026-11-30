"""Sprint line-up detection: which goal each team defends at a period start.

At the sprint whistle both teams line up on their own goal line and swim towards the centre, so
during the first seconds after the whistle the tracked team's caps enter the frame from the goal
it defends. The detector samples a few frames after every ``PeriodStart``, measures the tracked
and the opponent cap-color pixel mass (HSV, from the cap color hints) in the left and right
strips of the water band, and reports the side holding the tracked caps (relative to the
opponent caps) as the defended goal. The measurement is purely local (ffmpeg + OpenCV), so it
costs no API call. Periods without a clear signal abstain instead of guessing.

A single period start is a weak signal: the camera may not show the goal lines, swimmers enter
the frame a few seconds after the whistle, and sun glare or the referee's white clothing add
same-color clutter (hence the outer strips, the blob-size band and the exclusion zone around
large same-color objects). Each period therefore only votes with its score as weight, and the
orientation combines all periods under the end-swap rule.

Calibration (FULL_MATCH.mp4, 720p 4 fps mezzanine, white vs navy caps, frames at +3/+5/+7 s
after the sprint whistles at 9.0/560.5/1163.5/1799.0 s): scores +0.67, -0.49, -0.76, -0.54.
Period 2 reads the wrong side (true: LEFT), the other three are right; the weighted
match-level vote resolves period 1 = LEFT with confidence 0.60.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient
from video_analyzer.pass1.models import GoalSide
from video_analyzer.pass2.color_constants import canonical_color
from video_analyzer.pass2.team_classifier import color_mask
from video_analyzer.pipeline.orientation import PeriodSideObservation

logger = logging.getLogger(__name__)

DEFAULT_SAMPLE_OFFSETS_SEC: tuple[float, ...] = (3.0, 5.0, 7.0)
"""Seconds after the sprint whistle at which frames are sampled (swimmers enter the frame)."""

DEFAULT_MIN_SCORE: float = 0.15
"""Smallest absolute line-up score that still decides a period (otherwise it abstains)."""


@dataclass(frozen=True, slots=True)
class LineupGeometry:
    """Frame-relative regions and blob limits, independent of the frame resolution.

    Attributes:
        water_top: Top of the water band, as a share of the frame height.
        water_bottom: Bottom of the water band, as a share of the frame height.
        strip_width: Width of the left and right strips, as a share of the frame width.
        min_blob_area: Smallest cap blob, as a share of the frame area.
        max_blob_area: Largest cap blob, as a share of the frame area.
        large_object_area: Same-color blobs above this share (e.g. the referee) are excluded.
        exclusion_margin: Distance from a large object, as a share of the frame height, within
            which small blobs (fragments of that object) are ignored.
    """

    water_top: float = 0.40
    water_bottom: float = 0.75
    strip_width: float = 0.30
    min_blob_area: float = 1.45e-5
    max_blob_area: float = 1.93e-4
    large_object_area: float = 9.6e-4
    exclusion_margin: float = 0.056


@dataclass(frozen=True, slots=True)
class SideMass:
    """Cap-color pixel mass found in the left and right strips."""

    left: float = 0.0
    right: float = 0.0

    @property
    def total(self) -> float:
        return self.left + self.right

    def left_share(self) -> float:
        """Share of the mass in the left strip (0.5 when there is no mass at all)."""
        return self.left / self.total if self.total > 0.0 else 0.5

    def __add__(self, other: SideMass) -> SideMass:
        return SideMass(self.left + other.left, self.right + other.right)


@dataclass(frozen=True, slots=True)
class LineupMeasurement:
    """Tracked and opponent cap mass of one or more frames."""

    tracked: SideMass
    opponent: SideMass

    def __add__(self, other: LineupMeasurement) -> LineupMeasurement:
        return LineupMeasurement(self.tracked + other.tracked, self.opponent + other.opponent)

    @property
    def score(self) -> float:
        """Positive: the tracked team sits left of the opponent (defends LEFT); negative: RIGHT."""
        if self.tracked.total <= 0.0:
            return 0.0
        return self.tracked.left_share() - self.opponent.left_share()


@dataclass(frozen=True, slots=True)
class LineupDecision:
    """Defended side of one period start (``None`` when the signal is too weak)."""

    defended_side: GoalSide | None
    score: float


def _exclusion_mask(
    labels: np.ndarray, stats: np.ndarray, min_area: int, margin: int
) -> np.ndarray:
    """Pixels covered by large objects of the same color or within ``margin`` pixels of one."""
    large = [
        index for index in range(1, stats.shape[0]) if stats[index, cv2.CC_STAT_AREA] > min_area
    ]
    excluded = np.isin(labels, large).astype(np.uint8)
    if large and margin > 0:
        # A centred (2r + 1) kernel grows the mask by the full ``margin`` on every side.
        kernel = np.ones((2 * margin + 1, 2 * margin + 1), dtype=np.uint8)
        excluded = cv2.dilate(excluded, kernel)
    return excluded


def _side_mass(
    hsv: np.ndarray, color: str, geometry: LineupGeometry, frame_shape: tuple[int, int]
) -> SideMass:
    """Mass of cap-sized blobs of ``color`` in the left and right strips of the water band."""
    frame_area = float(frame_shape[0] * frame_shape[1])
    mask = color_mask(hsv, color)
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(mask)
    margin = round(geometry.exclusion_margin * frame_shape[0])
    excluded = _exclusion_mask(
        labels, stats, round(geometry.large_object_area * frame_area), margin
    )
    min_area, max_area = geometry.min_blob_area * frame_area, geometry.max_blob_area * frame_area
    width = float(hsv.shape[1])
    left = right = 0.0
    for index in range(1, count):
        area = float(stats[index, cv2.CC_STAT_AREA])
        center_x, center_y = centroids[index]
        if not min_area <= area <= max_area or excluded[int(center_y), int(center_x)]:
            continue
        relative_x = center_x / width
        if relative_x < geometry.strip_width:
            left += area
        elif relative_x > 1.0 - geometry.strip_width:
            right += area
    return SideMass(left, right)


def measure_lineup_frame(
    image_bgr: np.ndarray,
    tracked_color: str,
    opponent_color: str,
    geometry: LineupGeometry | None = None,
) -> LineupMeasurement:
    """Measure the tracked and opponent cap mass of one BGR frame.

    Args:
        tracked_color: Canonical HSV-table color of the tracked caps.
        opponent_color: Canonical HSV-table color of the opponent caps.
    """
    geometry = geometry or LineupGeometry()
    height = image_bgr.shape[0]
    band = image_bgr[int(geometry.water_top * height) : int(geometry.water_bottom * height)]
    if band.size == 0:
        return LineupMeasurement(SideMass(), SideMass())
    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    frame_shape = (image_bgr.shape[0], image_bgr.shape[1])
    return LineupMeasurement(
        tracked=_side_mass(hsv, tracked_color, geometry, frame_shape),
        opponent=_side_mass(hsv, opponent_color, geometry, frame_shape),
    )


def decide_lineup(
    measurements: Sequence[LineupMeasurement], min_score: float = DEFAULT_MIN_SCORE
) -> LineupDecision:
    """Combine the frames of one period start into a defended side (or an abstention)."""
    total = sum(measurements, LineupMeasurement(SideMass(), SideMass()))
    score = total.score
    if abs(score) < min_score:
        return LineupDecision(None, score)
    return LineupDecision("left" if score > 0 else "right", score)


FrameGrabber = Callable[[float], list[np.ndarray]]
"""Returns the BGR frames sampled after a period-start time (seconds)."""


class SprintLineupDetector:
    """Turns period-start times into :class:`PeriodSideObservation` values."""

    def __init__(
        self,
        geometry: LineupGeometry | None = None,
        min_score: float = DEFAULT_MIN_SCORE,
    ) -> None:
        self._geometry = geometry or LineupGeometry()
        self._min_score = min_score

    def observe(
        self,
        period_starts: Sequence[tuple[float, int]],
        grab_frames: FrameGrabber,
        tracked_hint: str | None,
        opponent_hint: str | None,
    ) -> tuple[list[PeriodSideObservation], list[str]]:
        """Observe the line-up at every ``(time_sec, period_number)`` start.

        Fails open: a start whose frames cannot be read is skipped with a warning.
        """
        tracked, opponent = canonical_color(tracked_hint), canonical_color(opponent_hint)
        if tracked is None or opponent is None or tracked == opponent:
            return [], [
                "Sprint line-up detection skipped: tracked and opponent cap color hints must "
                "name two different known colors."
            ]
        observations: list[PeriodSideObservation] = []
        warnings: list[str] = []
        for time_sec, period_number in period_starts:
            try:
                frames = grab_frames(time_sec)
            except FFmpegCancelledError:
                raise
            except (OSError, RuntimeError, ValueError) as exc:
                warnings.append(f"Sprint line-up frames at {time_sec}s unavailable: {exc}")
                continue
            decision = decide_lineup(
                [measure_lineup_frame(f, tracked, opponent, self._geometry) for f in frames],
                self._min_score,
            )
            logger.info(
                "Sprint line-up at %.1fs (period %d): score %+.2f -> %s",
                time_sec,
                period_number,
                decision.score,
                decision.defended_side or "abstain",
            )
            if decision.defended_side is not None:
                observations.append(
                    PeriodSideObservation(
                        period_number, decision.defended_side, min(1.0, abs(decision.score))
                    )
                )
        return observations, warnings


@dataclass(frozen=True, slots=True)
class SamplingWindow:
    """An ``extract_window_frames`` window whose frame grid hits the sample offsets."""

    center_sec: float
    half_window_sec: float
    sample_fps: float

    @property
    def start_sec(self) -> float:
        return self.center_sec - self.half_window_sec


def sampling_window(time_sec: float, sample_offsets_sec: Sequence[float]) -> SamplingWindow:
    """Window starting exactly at the first offset after ``time_sec``.

    ``extract_window_frames`` samples from the window start at ``sample_fps``, so the window must
    start at the first offset. One extra sampling step keeps the last offset inside it.
    """
    first, last = min(sample_offsets_sec), max(sample_offsets_sec)
    count = len(sample_offsets_sec)
    step = (last - first) / (count - 1) if count > 1 and last > first else 1.0
    half_window = (last - first + step) / 2.0
    return SamplingWindow(time_sec + first + half_window, half_window, 1.0 / step)


def mezzanine_frame_grabber(
    ffmpeg: FFmpegClient,
    mezzanine_path: Path,
    sample_offsets_sec: Sequence[float] = DEFAULT_SAMPLE_OFFSETS_SEC,
    cancel_event: threading.Event | None = None,
) -> FrameGrabber:
    """Frame grabber reading the sampled seconds after a start from the local mezzanine."""
    probe = ffmpeg.probe(mezzanine_path, cancel_event=cancel_event)

    def grab(time_sec: float) -> list[np.ndarray]:
        window = sampling_window(time_sec, sample_offsets_sec)
        frames = ffmpeg.extract_window_frames(
            video_path=mezzanine_path,
            center_sec=window.center_sec,
            half_window_sec=window.half_window_sec,
            total_duration_sec=probe.duration_sec,
            sample_fps=window.sample_fps,
            frame_width=probe.width,
            frame_height=probe.height,
            cancel_event=cancel_event,
            video_stream_index=probe.video_stream_index,
        )
        return [frame.image_bgr for frame in frames]

    return grab
