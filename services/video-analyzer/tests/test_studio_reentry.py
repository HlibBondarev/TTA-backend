"""The local scan for activity in the re-entry zones (#291)."""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from functools import cache, lru_cache
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from tests.protocol_support import FakeProtocolParser
from tests.studio_analysis_support import app_settings, period_map, protocol_of
from tests.studio_workspace import FakeStudio
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import INTERNAL_API_KEY_HEADER
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient
from video_analyzer.studio.errors import StudioProjectBusyError, StudioScanBusyError
from video_analyzer.studio.project_models import (
    StudioProject,
    StudioProjectPatchRequest,
    StudioSegmentMap,
)
from video_analyzer.studio.reentry_detector import StudioReentryDetector, _Scan
from video_analyzer.studio.reentry_models import (
    DetectReentryRequest,
    ReentryActivityHint,
    StudioReentryZone,
)
from video_analyzer.studio.reentry_scoring import (
    ZoneActivityMeter,
    activity_threshold,
    camera_motion,
    find_peaks,
    smoothed,
)

FFMPEG = shutil.which("ffmpeg") or ""
WIDTH, HEIGHT = 640, 360
WALL_HEIGHT = 110
VIDEO_SEC = 600
# Enough different waves that the water never looks still; a prime, so they come in any order.
_WAVE_COUNT = 61
CORNER = {"x": 0.8, "y": 0.7, "w": 0.2, "h": 0.3}
OTHER_CORNER = {"x": 0.0, "y": 0.7, "w": 0.2, "h": 0.3}
HOME_ZONE = {"teamSide": "home", **CORNER}
GUEST_ZONE = {"teamSide": "guest", **OTHER_CORNER}


# --------------------------------------------------------------------- a made-up pool


@lru_cache
def _wall() -> np.ndarray:
    """A wall with a pattern, wider than the picture, so that a camera can pan along it."""
    noise = np.random.default_rng(3).integers(0, 255, (WALL_HEIGHT, 2 * WIDTH), np.uint8)
    return cv2.normalize(cv2.GaussianBlur(noise, (0, 0), 3), None, 40, 220, cv2.NORM_MINMAX)


@cache
def _waves(seed: int) -> np.ndarray:
    noise = np.random.default_rng(seed).normal(0, 90, (HEIGHT - WALL_HEIGHT, WIDTH))
    return 120 + cv2.GaussianBlur(noise.astype(np.float32), (0, 0), 3)


def pool(
    time_sec: float, swimmers: tuple[tuple[int, int], ...] = (), pan_px: int = 0
) -> np.ndarray:
    """Return a frame: a wall, moving water with some play in the middle, and the swimmers.

    Args:
        time_sec: Makes the water and the play different in every frame.
        swimmers: Left upper corners of swimmers.
        pan_px: How far the camera has turned to the right.
    """
    moment = round(time_sec * 10)
    rng = np.random.default_rng(moment)
    wall = _wall()[:, pan_px : pan_px + WIDTH].astype(np.float32)
    frame = np.vstack([wall, _waves(moment % _WAVE_COUNT)])
    play = [(int(rng.integers(200, 420)), int(rng.integers(150, 250))) for _ in range(6)]
    for left, top in [*play, *swimmers]:
        frame[top : top + 18, left : left + 26] = 35
    return cv2.cvtColor(np.clip(frame, 0, 255).astype(np.uint8), cv2.COLOR_GRAY2BGR)


IN_HOME_ZONE = (560, 300)
IN_GUEST_ZONE = (50, 300)


def film_of(
    *visits: tuple[tuple[int, int], float, float],
    duration_sec: int = VIDEO_SEC,
    fps: float = 1.0,
    pan: Callable[[float], int] = lambda _: 0,
) -> Iterator[np.ndarray]:
    """Yield the frames of a video in which swimmers stay at some places for some time."""
    for index in range(round(duration_sec * fps)):
        time_sec = index / fps
        here = tuple(place for place, start, end in visits if start <= time_sec <= end)
        yield pool(time_sec, here, pan(time_sec))


# --------------------------------------------------------------------- schemas


@pytest.mark.parametrize(
    "wrong",
    [
        {"x": -0.1},
        {"w": 0.0},
        {"h": 0.0},
        {"x": 0.9, "w": 0.2},
        {"y": 0.8, "h": 0.21},
        {"x": float("nan")},
        {"teamSide": "referee"},
        {"periodNumbers": []},
        {"periodNumbers": [0]},
    ],
)
def test_a_zone_must_lie_inside_the_frame(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StudioReentryZone.model_validate(HOME_ZONE | wrong)


def test_a_zone_may_touch_the_edge_and_belong_to_some_periods() -> None:
    always = StudioReentryZone.model_validate(HOME_ZONE | {"x": 0.7, "w": 0.3, "y": 0.9, "h": 0.1})
    second_half = StudioReentryZone.model_validate(HOME_ZONE | {"periodNumbers": [3, 4]})

    assert always.applies_to(1)
    assert [second_half.applies_to(period) for period in (1, 2, 3, 4)] == [False, False, True, True]


@pytest.mark.parametrize(
    "wrong",
    [
        {"zones": []},
        {"sampleFps": 0.4},
        {"sampleFps": 4.1},
        {"minGapSec": 1.9},
        {"minGapSec": 121},
        {"sensitivity": 1.1},
        {"unknown": 1},
    ],
)
def test_the_options_of_a_scan_have_limits(wrong: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DetectReentryRequest.model_validate({"zones": [HOME_ZONE]} | wrong)


# --------------------------------------------------------------------- scoring


def _activity(frames: Iterator[np.ndarray], fps: float = 1.0) -> np.ndarray:
    meter = ZoneActivityMeter([tuple(CORNER.values()), tuple(OTHER_CORNER.values())], fps)
    return np.array([meter.measure(frame) for frame in frames])


def test_only_the_zone_that_somebody_enters_gets_busy() -> None:
    activity = _activity(film_of((IN_HOME_ZONE, 30, 50), duration_sec=80))

    home, guest = activity[:, 0], activity[:, 1]
    busiest = {int(second) for second in np.argsort(-np.nan_to_num(home))[:2]}
    assert busiest == {30, 51}, "somebody comes at 30 s and is gone at 51 s"
    assert home[30] > 0.15
    assert max(home[1:30].max(), guest[1:].max()) < 0.08


def test_a_player_who_stays_becomes_a_part_of_the_background() -> None:
    home = _activity(film_of((IN_HOME_ZONE, 20, 100), duration_sec=100))[:, 0]

    assert home[21:26].mean() > home[90:].mean() + 0.05
    assert home[90:].mean() < 0.03


def test_a_moving_camera_makes_no_zone_busy() -> None:
    def pan(time_sec: float) -> int:
        return round(12 * min(max(time_sec - 20, 0), 20))

    # The pattern of the wall lies in the zones, so everything in them changes.
    meter = ZoneActivityMeter([(0.0, 0.0, 0.3, 0.3), (0.7, 0.0, 0.3, 0.3)], 1.0)
    activity = np.array([meter.measure(f) for f in film_of(duration_sec=60, pan=pan)])

    assert np.isnan(activity[21:40]).all(), "nothing can be compared during the pan"
    assert np.nanmax(activity) < 0.05


def test_the_camera_moves_if_nothing_keeps_still() -> None:
    def motion(first: np.ndarray, second: np.ndarray) -> float:
        before, after = (
            cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY).astype(np.float32) for frame in (first, second)
        )
        return camera_motion(cv2.absdiff(after, before), after)

    assert motion(pool(1), pool(2, (IN_HOME_ZONE,))) < 0.1
    assert motion(pool(1), pool(2, pan_px=20)) > 0.5
    plain = np.full((HEIGHT, WIDTH, 3), 90, np.uint8)
    assert motion(plain, plain + 100) == 0.0


def test_after_a_reset_the_next_frame_is_the_first_one() -> None:
    meter = ZoneActivityMeter([tuple(CORNER.values())], 1.0)
    meter.measure(pool(0))
    meter.reset()

    assert np.isnan(meter.measure(pool(1, (IN_HOME_ZONE,)))).all()


def test_missing_samples_stay_missing_and_do_not_count() -> None:
    values = np.array([np.nan, 1.0, 4.0, 1.0, np.nan])

    assert smoothed(values, 3) == pytest.approx([np.nan, 2.5, 2.0, 2.5, np.nan], nan_ok=True)
    assert smoothed(values, 1) == pytest.approx(values, nan_ok=True)


def test_the_threshold_adapts_to_the_zone_and_the_sensitivity() -> None:
    calm, wavy = np.array([0.0, 0.01, 0.0, 0.01]), np.array([0.0, 0.2, 0.05, 0.3, 0.1])

    levels = [activity_threshold(calm, sensitivity)[1] for sensitivity in (0.0, 0.5, 1.0)]

    assert levels == sorted(levels, reverse=True)
    assert activity_threshold(wavy, 0.5)[1] > activity_threshold(calm, 0.5)[1]


def test_peaks_are_separate_if_the_activity_falls_in_between() -> None:
    values = np.zeros(40)
    values[5:8] = [0.2, 0.5, 0.2]
    values[20:27] = [0.3, 0.6, 0.55, 0.57, 0.2, 0.45, 0.2]
    values[30] = np.nan

    peaks = list(find_peaks(values, 0.5))

    assert [(peak.index, peak.first, peak.last) for peak in peaks] == [
        (6, 5, 7),
        (21, 20, 26),
        (25, 20, 26),
    ]
    assert all(0.5 <= peak.score < 1.0 for peak in peaks)
    assert list(find_peaks(np.full(5, np.nan), 0.5)) == []


# --------------------------------------------------------------------- the scan of a project


@pytest.fixture
def studio(analysed_studio: tuple[FakeStudio, UUID]) -> FakeStudio:
    """One analysed project of 600 s, in which play stands still from 200 to 240 s."""
    return analysed_studio[0]


@pytest.fixture
def project_id(analysed_studio: tuple[FakeStudio, UUID]) -> UUID:
    return analysed_studio[1]


def _detector(studio: FakeStudio, **options: Any) -> StudioReentryDetector:
    ffmpeg: Any = studio.ffmpeg
    return StudioReentryDetector(studio.analyses, ffmpeg, **options)


def _request(*zones: dict[str, Any], **options: Any) -> DetectReentryRequest:
    return DetectReentryRequest.model_validate({"zones": list(zones or [HOME_ZONE]), **options})


def _moments(hints: list[ReentryActivityHint]) -> list[tuple[str, int]]:
    return [(hint.team_side, round(hint.video_time_sec)) for hint in hints]


def test_a_scan_reports_who_entered_when_and_saves_it(studio: FakeStudio, project_id: UUID) -> None:
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 118), (IN_GUEST_ZONE, 210, 400))

    response = _detector(studio).detect(project_id, _request(HOME_ZONE, GUEST_ZONE))

    hints = response.reentry_activity_hints
    (sampling,) = studio.ffmpeg.samplings
    assert (sampling["fps"], sampling["size"]) == (1.0, (1920, 1080))
    assert sampling["output_width"] == 640
    assert sampling["path"] == studio.store.review_video(studio.store.get(project_id))
    assert (response.project_id, response.zones_scanned, response.sample_fps) == (
        project_id,
        2,
        1.0,
    )
    found = _moments(hints)
    assert found[0][0] == "home"
    assert abs(found[0][1] - 100) <= 2
    assert ("guest", True) in {(side, abs(at - 210) <= 2) for side, at in found}
    during = {hint.during_stoppage for hint in hints if hint.team_side == "guest"}
    assert True in during
    assert not hints[0].during_stoppage
    assert all(hint.start_sec <= hint.video_time_sec <= hint.end_sec for hint in hints)
    assert {hint.period_number for hint in hints} == {1}
    project = studio.store.get(project_id)
    assert project.reentry_activity_hints == hints
    assert [zone.team_side for zone in project.reentry_zones] == ["home", "guest"]
    assert not project.analysis_state.is_stale


def test_a_trial_scan_changes_nothing(studio: FakeStudio, project_id: UUID) -> None:
    before = studio.store.get(project_id)
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 118))

    response = _detector(studio).detect(project_id, _request(saveToProject=False))

    assert len(response.reentry_activity_hints) >= 1
    assert studio.store.get(project_id) == before


def test_hints_of_one_team_keep_their_distance(studio: FakeStudio, project_id: UUID) -> None:
    visits = [(IN_HOME_ZONE, 100, 104), (IN_HOME_ZONE, 115, 119), (IN_GUEST_ZONE, 103, 107)]

    def scan(min_gap_sec: float) -> list[tuple[str, int]]:
        studio.ffmpeg.sampled_frames = film_of(*visits)
        request = _request(HOME_ZONE, GUEST_ZONE, minGapSec=min_gap_sec)
        return _moments(_detector(studio).detect(project_id, request).reentry_activity_hints)

    far, near = scan(60.0), scan(8.0)

    assert [side for side, _ in far].count("home") == 1
    # The other team has its own hints.
    assert [side for side, _ in far].count("guest") == 1
    times = [at for side, at in near if side == "home"]
    assert len(times) == 2
    assert times[1] - times[0] >= 8


def test_a_zone_only_counts_in_its_periods(studio: FakeStudio) -> None:
    project_id = studio.add_project(period_map((1, 300.0), (2, 300.0), folder="X:/missing"))
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 110), (IN_HOME_ZONE, 400, 410))
    zones = [
        HOME_ZONE | {"periodNumbers": [1]},
        HOME_ZONE | {"teamSide": "guest", "periodNumbers": [2, 3]},
        HOME_ZONE | {"periodNumbers": [5]},
    ]

    response = _detector(studio).detect(project_id, _request(*zones, minGapSec=30))

    hints = response.reentry_activity_hints
    assert [(hint.team_side, hint.period_number) for hint in hints] == [("home", 1), ("guest", 2)]
    assert response.zones_scanned == 2, "nobody recorded period 5"
    assert not any(hint.during_stoppage for hint in hints), "there is no draft yet"


def test_a_cut_between_two_clips_is_no_activity(studio: FakeStudio) -> None:
    project_id = studio.add_project(period_map((1, 60.0), (1, 60.0), folder="X:/missing"))
    # The second clip shows a player in the zone from its first frame on.
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 60, 200), duration_sec=120)

    response = _detector(studio).detect(project_id, _request())

    assert response.reentry_activity_hints == []


def test_a_draft_of_another_video_tells_no_stoppages(studio: FakeStudio, project_id: UUID) -> None:
    longer = period_map((1, 620.0), folder="X:/missing")
    studio.store.update(project_id, lambda project: project.with_stitch(segment_map=longer))
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 210, 220), duration_sec=620)

    response = _detector(studio).detect(project_id, _request())

    assert response.reentry_activity_hints
    assert not any(hint.during_stoppage for hint in response.reentry_activity_hints)


def _stitch_again(studio: FakeStudio, project_id: UUID, segment_map: StudioSegmentMap) -> None:
    """Replace the review video of a project like a new stitch."""
    video = studio.store.project_dir(project_id) / "_new.mp4"
    video.write_bytes(b"another review")
    changes = {"status": "completed", "completed_at": datetime.now(UTC), "segment_map": segment_map}
    studio.store.publish_review(project_id, video, lambda project: project.with_stitch(**changes))


def _is_during_stoppage(studio: FakeStudio, project_id: UUID) -> bool:
    """Scan a video in which somebody enters at 210 s; by the draft, play stands still then."""
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 210, 220))
    (hint,) = _detector(studio).detect(project_id, _request()).reentry_activity_hints
    return hint.during_stoppage


def _two_clips(*, is_reversed: bool = False) -> StudioSegmentMap:
    """Return a video of 600 s made of two clips of the same length."""
    segment_map = period_map((1, 300.0), (1, 300.0), folder="X:/missing")
    first, second = segment_map.segments
    if not is_reversed:
        return segment_map
    swapped = [
        first.model_copy(update={"clip_id": second.clip_id, "source_path": second.source_path}),
        second.model_copy(update={"clip_id": first.clip_id, "source_path": first.source_path}),
    ]
    return segment_map.model_copy(update={"segments": swapped})


def test_a_draft_only_tells_the_stoppages_of_its_own_review_video(
    studio: FakeStudio, project_id: UUID
) -> None:
    _stitch_again(studio, project_id, _two_clips())
    studio.analyze(project_id)
    assert _is_during_stoppage(studio, project_id)

    # Another protocol makes the draft stale, but the video is still the same.
    protocol = protocol_of([(1, "7:00", "white", 2, "\u0413")])
    patched = studio.store.patch(project_id, StudioProjectPatchRequest(protocol=protocol))
    assert patched.analysis_state.is_stale
    assert _is_during_stoppage(studio, project_id)

    _stitch_again(studio, project_id, _two_clips(is_reversed=True))

    assert studio.analyses.draft(project_id).time_anchors, "the old draft is still there"
    assert not _is_during_stoppage(studio, project_id)


def test_every_review_video_has_an_id_that_its_draft_keeps(
    studio: FakeStudio, project_id: UUID
) -> None:
    assert studio.analyses.draft(project_id).stitch_id is None, "the video is older than the ids"
    found = []
    for _ in range(2):
        _stitch_again(studio, project_id, _two_clips())
        draft = studio.analyze(project_id)
        assert draft.stitch_id == studio.store.get(project_id).stitch_state.stitch_id
        found.append(draft.stitch_id)

    assert None not in found
    assert found[0] != found[1]
    legacy = {"schemaVersion": "1.0"} | draft.model_dump(mode="json", by_alias=True)
    del legacy["stitchId"]
    assert type(draft).model_validate(legacy).stitch_id is None


@pytest.mark.parametrize(("stitched_after_sec", "expected"), [(-60, True), (60, False)])
def test_an_old_review_video_must_not_be_newer_than_the_draft(
    studio: FakeStudio, project_id: UUID, stitched_after_sec: int, expected: bool
) -> None:
    created_at = studio.analyses.draft(project_id).created_at
    completed_at = created_at + timedelta(seconds=stitched_after_sec)
    studio.store.update(project_id, lambda project: project.with_stitch(completed_at=completed_at))

    assert _is_during_stoppage(studio, project_id) is expected


def test_zones_can_be_entered_without_a_scan(studio: FakeStudio, project_id: UUID) -> None:
    patch = StudioProjectPatchRequest.model_validate({"reentryZones": [HOME_ZONE]})

    project = studio.store.patch(project_id, patch)

    assert [zone.team_side for zone in project.reentry_zones] == ["home"]
    assert not project.analysis_state.is_stale
    assert not project.stitch_state.is_stale
    stored = StudioProject.model_validate_json(project.model_dump_json(by_alias=True))
    assert stored.reentry_zones == project.reentry_zones


def test_a_new_review_video_makes_the_hints_useless(
    studio: FakeStudio, project_id: UUID, tmp_path: Path
) -> None:
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 118))
    _detector(studio).detect(project_id, _request())
    video = tmp_path / "new.mp4"
    video.write_bytes(b"another review")

    studio.store.publish_review(project_id, video, lambda project: project)

    project = studio.store.get(project_id)
    assert project.reentry_activity_hints == []
    assert len(project.reentry_zones) == 1


def test_a_video_replaced_during_the_scan_gets_no_hints(
    studio: FakeStudio, project_id: UUID
) -> None:
    def frames() -> Iterator[np.ndarray]:
        other = period_map((1, 300.0), folder="X:/missing")
        studio.store.update(project_id, lambda project: project.with_stitch(segment_map=other))
        yield from film_of((IN_HOME_ZONE, 100, 118))

    studio.ffmpeg.sampled_frames = frames()
    detector, request = _detector(studio), _request()

    with pytest.raises(StudioProjectBusyError, match="replaced during the scan"):
        detector.detect(project_id, request)

    assert studio.store.get(project_id).reentry_activity_hints == []


def test_an_equal_video_stitched_during_the_scan_gets_no_hints(
    studio: FakeStudio, project_id: UUID
) -> None:
    segment_map = studio.store.get(project_id).stitch_state.segment_map
    assert segment_map is not None

    def frames() -> Iterator[np.ndarray]:
        _stitch_again(studio, project_id, segment_map)
        yield from film_of((IN_HOME_ZONE, 100, 118))

    studio.ffmpeg.sampled_frames = frames()
    detector, request = _detector(studio), _request()

    with pytest.raises(StudioProjectBusyError, match="replaced during the scan"):
        detector.detect(project_id, request)

    project = studio.store.get(project_id)
    assert project.stitch_state.segment_map == segment_map
    assert (project.reentry_activity_hints, project.reentry_zones) == ([], [])


def test_a_scan_without_zones_finds_nothing() -> None:
    scan = _Scan(_two_clips(), _request(HOME_ZONE | {"periodNumbers": [5]}))
    scan.add(pool(0.0))

    assert (scan.used_zone_count, scan.hints({})) == (0, [])


def test_a_stopping_service_ends_the_scan(studio: FakeStudio, project_id: UUID) -> None:
    detector, request = _detector(studio), _request()
    studio.ffmpeg.sampled_frames = [FFmpegCancelledError("cancelled")]

    detector.shutdown()
    with pytest.raises(StudioScanBusyError, match="stopping"):
        detector.detect(project_id, request)

    assert studio.ffmpeg.samplings[0]["cancel_event"].is_set()


# --------------------------------------------------------------------- the endpoint


@pytest.fixture
def client(tmp_path: Path, studio: FakeStudio) -> Iterator[TestClient]:
    app = create_app(
        settings=app_settings(),
        orchestrator=_build_mock_orchestrator(work_dir=tmp_path),
        protocol_parser=FakeProtocolParser(),
        studio_services=studio.services(),
    )
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: "secret-test-key"}) as client:
        yield client


def _url(project_id: UUID) -> str:
    return f"/v1/studio/projects/{project_id}/detect-reentry"


def test_the_endpoint_returns_the_hints(
    client: TestClient, studio: FakeStudio, project_id: UUID
) -> None:
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 118))

    response = client.post(_url(project_id), json={"zones": [HOME_ZONE]})

    assert response.status_code == 200
    body = response.json()
    assert body.keys() == {
        "projectId",
        "sampleFps",
        "elapsedSec",
        "zonesScanned",
        "reentryActivityHints",
    }
    assert body["reentryActivityHints"][0].keys() == {
        "teamSide",
        "periodNumber",
        "videoTimeSec",
        "startSec",
        "endSec",
        "score",
        "duringStoppage",
    }
    project = client.get(f"/v1/studio/projects/{project_id}").json()
    assert project["reentryActivityHints"] == body["reentryActivityHints"]
    assert project["reentryZones"][0] == HOME_ZONE | {"periodNumbers": None}


def test_zones_of_other_periods_need_no_scan(
    client: TestClient, studio: FakeStudio, project_id: UUID
) -> None:
    studio.ffmpeg.sampled_frames = film_of((IN_HOME_ZONE, 100, 118))
    assert client.post(_url(project_id), json={"zones": [HOME_ZONE]}).json()["reentryActivityHints"]
    studio.ffmpeg.samplings.clear()
    studio.ffmpeg.sampled_frames = film_of(duration_sec=10)
    later = HOME_ZONE | {"periodNumbers": [5]}

    trial = client.post(_url(project_id), json={"zones": [later], "saveToProject": False})
    assert trial.status_code == 200
    assert studio.store.get(project_id).reentry_activity_hints, "a trial changes nothing"
    response = client.post(_url(project_id), json={"zones": [later]})

    assert response.status_code == 200
    body = response.json()
    assert (body["zonesScanned"], body["reentryActivityHints"]) == (0, [])
    assert studio.ffmpeg.samplings == [], "the video was not decoded"
    project = client.get(f"/v1/studio/projects/{project_id}").json()
    assert (project["reentryZones"], project["reentryActivityHints"]) == ([later], [])


def test_the_endpoint_tells_what_is_missing(
    client: TestClient, studio: FakeStudio, project_id: UUID
) -> None:
    body = {"zones": [HOME_ZONE]}

    assert client.post(_url(uuid4()), json=body).status_code == 404
    invalid = client.post(_url(project_id), json={"zones": [HOME_ZONE | {"w": 0.5}]})
    assert invalid.status_code == 422

    studio.ffmpeg.sampled_frames = [RuntimeError("damaged")]
    damaged = client.post(_url(project_id), json=body)
    assert (damaged.status_code, "damaged" in damaged.json()["detail"]) == (500, True)

    studio.store.update(project_id, lambda project: project.with_stitch(status="processing"))
    assert client.post(_url(project_id), json=body).status_code == 409
    studio.store.update(
        project_id, lambda project: project.with_stitch(status="failed", segment_map=None)
    )
    assert client.post(_url(project_id), json=body).status_code == 409


def test_only_one_video_is_scanned_at_once(
    client: TestClient, studio: FakeStudio, project_id: UUID
) -> None:
    answers: list[int] = []

    def frames() -> Iterator[np.ndarray]:
        answers.append(client.post(_url(project_id), json={"zones": [HOME_ZONE]}).status_code)
        yield from film_of(duration_sec=10)

    studio.ffmpeg.sampled_frames = frames()
    first = client.post(_url(project_id), json={"zones": [HOME_ZONE]})
    studio.ffmpeg.sampled_frames = film_of(duration_sec=10)
    later = client.post(_url(project_id), json={"zones": [HOME_ZONE]})

    assert answers == [503]
    assert (first.status_code, later.status_code) == (200, 200)


def test_a_scan_waits_for_a_free_decoder(
    studio: FakeStudio, project_id: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("video_analyzer.studio.reentry_detector._DECODER_WAIT_SEC", 0.01)
    slots = threading.BoundedSemaphore(1)
    detector, request = _detector(studio, decoder_slots=slots), _request()

    with slots, pytest.raises(StudioScanBusyError, match="decoders"):
        detector.detect(project_id, request)

    studio.ffmpeg.sampled_frames = film_of(duration_sec=5)
    assert detector.detect(project_id, request).reentry_activity_hints == []


# --------------------------------------------------------------------- with a real FFmpeg

_REAL_FPS = 10
_REAL_SEC = 50


@pytest.fixture(scope="module")
def pool_video(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """50 s: a swimmer is in the home zone from 12 to 18 s, and the camera pans from 28 to 40 s."""

    def pan(time_sec: float) -> int:
        return round(25 * min(max(time_sec - 28, 0), 12))

    video = tmp_path_factory.mktemp("reentry") / "pool.mp4"
    command = [FFMPEG, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24"]
    command += ["-s", f"{WIDTH}x{HEIGHT}", "-r", str(_REAL_FPS), "-i", "pipe:0"]
    command += ["-c:v", "libx264", "-preset", "veryfast", "-g", str(2 * _REAL_FPS)]
    command += ["-pix_fmt", "yuv420p", str(video)]
    frames = film_of((IN_HOME_ZONE, 12, 18), duration_sec=_REAL_SEC, fps=_REAL_FPS, pan=pan)
    content = b"".join(frame.tobytes() for frame in frames)
    subprocess.run(command, input=content, check=True, timeout=60)
    return video


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize("sample_fps", [1.0, 2.0])
def test_a_real_video_shows_the_swimmer_but_not_the_pan(
    pool_video: Path, tmp_path: Path, sample_fps: float
) -> None:
    studio = FakeStudio(tmp_path / "projects", ffmpeg=None)
    project_id = studio.add_project(period_map((1, float(_REAL_SEC)), folder="X:/missing"))
    review = studio.store.review_video(studio.store.get(project_id))
    assert review is not None
    shutil.copyfile(pool_video, review)
    wall_zone = {"teamSide": "guest", "x": 0.0, "y": 0.0, "w": 0.3, "h": 0.3}

    response = StudioReentryDetector(studio.analyses, FFmpegClient(FFMPEG)).detect(
        project_id, _request(HOME_ZONE, wall_zone, sampleFps=sample_fps, minGapSec=3)
    )

    found = _moments(response.reentry_activity_hints)
    assert found, "the swimmer was not seen"
    assert {side for side, _ in found} == {"home"}
    assert abs(found[0][1] - 12) <= 2
    assert all(at <= 21 for _, at in found), "the pan of the camera counted as activity"
    studio.manager.shutdown()


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
@pytest.mark.parametrize(("sample_fps", "expected"), [(0.5, 25), (1.0, 50), (4.0, 200)])
def test_real_frames_come_at_a_steady_rate(
    pool_video: Path, sample_fps: float, expected: int
) -> None:
    client = FFmpegClient(FFMPEG)

    shapes = [
        frame.shape
        for frame in client.iter_sampled_frames(
            pool_video, sample_fps, (1920, 1080), output_width=320, duration_sec=_REAL_SEC
        )
    ]

    assert abs(len(shapes) - expected) <= 1
    assert set(shapes) == {(180, 320, 3)}


@pytest.mark.skipif(not FFMPEG, reason="needs ffmpeg")
def test_a_real_scan_of_a_damaged_video_fails(tmp_path: Path) -> None:
    damaged = tmp_path / "damaged.mp4"
    damaged.write_bytes(b"no video")
    frames = FFmpegClient(FFMPEG).iter_sampled_frames(
        damaged, 1.0, (1920, 1080), output_width=640, duration_sec=10.0
    )

    with pytest.raises(RuntimeError, match="sampled frames failed"):
        next(frames)
