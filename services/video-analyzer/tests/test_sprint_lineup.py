"""Sprint line-up detector on synthetic frames (issue #176)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.pipeline.orientation import PeriodSideObservation
from video_analyzer.pipeline.sprint_lineup import (
    LineupGeometry,
    LineupMeasurement,
    SideMass,
    SprintLineupDetector,
    decide_lineup,
    measure_lineup_frame,
    mezzanine_frame_grabber,
)

HEIGHT, WIDTH = 720, 1280
WATER_HSV = (100, 120, 90)  # saturated teal water: matches neither cap color
WHITE_HSV = (0, 10, 230)
NAVY_HSV = (115, 60, 60)
WATER_ROW = 400  # inside the default 0.40-0.75 water band


def _frame(white_xs: list[float] = (), navy_xs: list[float] = ()) -> np.ndarray:
    """A water frame with small round caps at the given relative x positions."""
    hsv = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    hsv[:] = WATER_HSV
    for xs, color in ((white_xs, WHITE_HSV), (navy_xs, NAVY_HSV)):
        for index, x in enumerate(xs):
            center = (int(x * WIDTH), WATER_ROW + 25 * index)
            cv2.circle(hsv, center, 5, color, thickness=-1)
    return cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)


def _lineup(tracked_side: str) -> np.ndarray:
    left, right = [0.05, 0.12, 0.2], [0.8, 0.88, 0.95]
    if tracked_side == "left":
        return _frame(white_xs=left, navy_xs=right)
    return _frame(white_xs=right, navy_xs=left)


@pytest.mark.parametrize("side", ["left", "right"])
def test_tracked_caps_on_one_side_mean_the_team_defends_that_goal(side: str) -> None:
    measurement = measure_lineup_frame(_lineup(side), "white", "blue")

    decision = decide_lineup([measurement])

    assert decision.defended_side == side
    assert abs(decision.score) == pytest.approx(1.0)


def test_caps_in_the_centre_column_are_ignored() -> None:
    measurement = measure_lineup_frame(_frame(white_xs=[0.5], navy_xs=[0.45]), "white", "blue")

    assert measurement.tracked.total == 0.0
    assert measurement.opponent.total == 0.0


def test_caps_outside_the_water_band_are_ignored() -> None:
    hsv = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    hsv[:] = WATER_HSV
    cv2.circle(hsv, (60, 100), 5, WHITE_HSV, thickness=-1)  # far deck, above the band
    frame = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)

    assert measure_lineup_frame(frame, "white", "blue").tracked.total == 0.0


def test_empty_water_abstains() -> None:
    decision = decide_lineup([measure_lineup_frame(_frame(), "white", "blue")])

    assert decision.defended_side is None
    assert decision.score == pytest.approx(0.0)


def test_large_white_objects_and_their_fragments_are_excluded() -> None:
    hsv = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    hsv[:] = WATER_HSV
    cv2.rectangle(hsv, (200, 300), (330, 540), WHITE_HSV, thickness=-1)  # the referee
    cv2.circle(hsv, (345, 420), 4, WHITE_HSV, thickness=-1)  # a detached sleeve fragment
    frame = cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)

    assert measure_lineup_frame(frame, "white", "blue").tracked.total == 0.0


def test_weak_mixed_signal_abstains() -> None:
    frame = _frame(white_xs=[0.05, 0.9], navy_xs=[0.1, 0.85])

    assert decide_lineup([measure_lineup_frame(frame, "white", "blue")]).defended_side is None


def test_frames_of_one_start_are_combined() -> None:
    frames = [_lineup("left"), _frame(), _lineup("left")]

    decision = decide_lineup([measure_lineup_frame(f, "white", "blue") for f in frames])

    assert decision.defended_side == "left"


def test_score_without_tracked_mass_is_zero() -> None:
    measurement = LineupMeasurement(SideMass(), SideMass(left=50.0))

    assert measurement.score == pytest.approx(0.0)


def test_side_mass_without_pixels_is_neutral() -> None:
    assert SideMass().left_share() == pytest.approx(0.5)


# ------------------------------------------------------------------ detector


def test_detector_turns_four_period_starts_into_observations() -> None:
    frames = {9.0: "left", 560.5: "left", 1163.5: "right", 1799.0: "right"}
    starts = [(9.0, 1), (560.5, 2), (1163.5, 3), (1799.0, 4)]

    observations, warnings = SprintLineupDetector().observe(
        starts, lambda t: [_lineup(frames[t])], "white", "navy"
    )

    assert warnings == []
    assert [o.defended_side for o in observations] == ["left", "left", "right", "right"]
    assert all(isinstance(o, PeriodSideObservation) for o in observations)


def test_detector_skips_unreadable_starts_with_a_warning() -> None:
    def grab(time_sec: float) -> list[np.ndarray]:
        if time_sec > 100.0:
            raise RuntimeError("decode failed")
        return [_lineup("left")]

    observations, warnings = SprintLineupDetector().observe(
        [(9.0, 1), (560.5, 2)], grab, "white", "blue"
    )

    assert [o.period_number for o in observations] == [1]
    assert len(warnings) == 1


def test_detector_propagates_cancellation() -> None:
    def grab(_time_sec: float) -> list[np.ndarray]:
        raise FFmpegCancelledError("cancelled")

    with pytest.raises(FFmpegCancelledError):
        SprintLineupDetector().observe([(9.0, 1)], grab, "white", "blue")


@pytest.mark.parametrize(
    ("tracked", "opponent"), [(None, "blue"), ("white", "white"), ("teal", "blue")]
)
def test_detector_needs_two_different_known_cap_colors(
    tracked: str | None, opponent: str | None
) -> None:
    observations, warnings = SprintLineupDetector().observe(
        [(9.0, 1)], lambda _t: [_lineup("left")], tracked, opponent
    )

    assert observations == []
    assert len(warnings) == 1


def _referee_frame(fragment_offset_px: int, cap_offset_px: int) -> np.ndarray:
    """A large white object on the right with a fragment and a cap at given distances."""
    hsv = np.zeros((HEIGHT, WIDTH, 3), dtype=np.uint8)
    hsv[:] = WATER_HSV
    cv2.rectangle(hsv, (900, 300), (1000, 540), WHITE_HSV, thickness=-1)
    cv2.circle(hsv, (1000 + fragment_offset_px, 380), 4, WHITE_HSV, thickness=-1)
    cv2.circle(hsv, (1000 + cap_offset_px, 460), 5, WHITE_HSV, thickness=-1)
    return cv2.cvtColor(hsv, cv2.COLOR_HSV2BGR)


def test_exclusion_covers_the_full_configured_margin() -> None:
    margin_px = round(LineupGeometry().exclusion_margin * HEIGHT)  # 40 px at 720p
    # Fragment edge sits between half and the full margin; the cap lies well beyond it.
    frame = _referee_frame(fragment_offset_px=margin_px * 3 // 4 + 4, cap_offset_px=90)

    measurement = measure_lineup_frame(frame, "white", "blue")

    cap_area = measure_lineup_frame(_frame(white_xs=[0.9]), "white", "blue").tracked.right
    assert measurement.tracked.right == pytest.approx(cap_area)


class _SeekingFFmpeg:
    """Records accurate single-frame seeks; returns no frame past ``end_sec``."""

    def __init__(self, end_sec: float = 1e9) -> None:
        self.times: list[float] = []
        self._end_sec = end_sec

    def probe(self, _path, cancel_event=None):
        return SimpleNamespace(width=64, height=36, duration_sec=60.0, video_stream_index=0)

    def extract_frame_at(self, _path, time_sec, frame_width, frame_height, **_kwargs):
        self.times.append(time_sec)
        if time_sec > self._end_sec:
            return None
        return np.zeros((frame_height, frame_width, 3), dtype=np.uint8)


def test_grabber_reads_exactly_the_configured_offsets_after_the_start() -> None:
    ffmpeg = _SeekingFFmpeg()

    frames = mezzanine_frame_grabber(ffmpeg, Path("mezzanine.mp4"))(560.5)  # type: ignore[arg-type]

    assert ffmpeg.times == [563.5, 565.5, 567.5]
    assert len(frames) == 3


def test_grabber_skips_offsets_past_the_end_of_the_video() -> None:
    ffmpeg = _SeekingFFmpeg(end_sec=12.0)

    frames = mezzanine_frame_grabber(ffmpeg, Path("mezzanine.mp4"))(6.0)  # type: ignore[arg-type]

    assert len(frames) == 2
