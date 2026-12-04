"""Tests for #204: water mask, world-static suppression and temporal ball selection."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import cv2
import numpy as np
import pytest
from pydantic import ValidationError

from tests.test_orchestrator_and_api import MockDetector, MockFFmpegClient
from tests.test_pass2_debug_and_attribution import _event_json, _run
from video_analyzer.cli import _parse_pool_roi
from video_analyzer.config import Settings
from video_analyzer.detectors.base import BaseObjectDetector, CanonicalRole, Detection
from video_analyzer.media.ffmpeg_client import ExtractedFrame
from video_analyzer.pass2.debug_artifacts import detection_label, write_detection_overlay
from video_analyzer.pass2.refined_matching import (
    FRAME_EVIDENCE_SCHEMA_VERSION,
    LEGACY_FRAME_EVIDENCE_SCHEMA_VERSION,
    CandidateSample,
    FrameEvidence,
    SceneEvidence,
    refine_match,
    scene_evidence,
)
from video_analyzer.pass2.scene_filter import (
    IDENTITY,
    BallSighting,
    FrameWarp,
    RejectReason,
    SceneFilter,
    WaterMask,
    WaterMaskSource,
    apply,
    build_water_mask,
    compose,
    invert,
    reference_transforms,
    select_balls,
    static_reject_reasons,
)
from video_analyzer.pass2.tracker import BoTSortTracker, FrameDetection, TrackingResult
from video_analyzer.schemas.request import AnalyzeJobRequest, RuntimeHints
from video_analyzer.sport.profile import (
    DEFAULT_BALL_FILTER_SPEC,
    WATER_POLO_WATER_MASK_SPEC,
    DefaultProfile,
    WaterPoloProfile,
)

FRAME_W, FRAME_H = 640, 360
WATERLINE_Y = 160
STEP_SEC = 0.25
DECK_BGR = (150, 150, 150)
CONE = (300.0, 120.0, 312.0, 136.0)
BALL_SIZE = 12.0
SPEC = DEFAULT_BALL_FILTER_SPEC
WATER = WATER_POLO_WATER_MASK_SPEC


def _hsv_to_bgr(hue: int, saturation: int, value: int) -> tuple[int, int, int]:
    pixel = cv2.cvtColor(np.uint8([[[hue, saturation, value]]]), cv2.COLOR_HSV2BGR)[0, 0]
    return int(pixel[0]), int(pixel[1]), int(pixel[2])


WATER_BGR = _hsv_to_bgr(103, 110, 105)
GLARE_BGR = _hsv_to_bgr(103, 20, 110)
SKY_BGR = _hsv_to_bgr(106, 60, 130)


def _pool_image(*, glare: bool = False, sky: bool = False) -> np.ndarray:
    """Gray deck above ``WATERLINE_Y``, teal water below (optional glare and sky patches)."""
    image = np.full((FRAME_H, FRAME_W, 3), DECK_BGR, dtype=np.uint8)
    image[WATERLINE_Y:, :] = WATER_BGR
    if glare:
        image[WATERLINE_Y:260, :160] = GLARE_BGR
    if sky:
        image[:60, :] = SKY_BGR
    return image


def _frames(images: list[np.ndarray]) -> list[ExtractedFrame]:
    return [
        ExtractedFrame(index=i, video_time_sec=10.0 + i * STEP_SEC, image_bgr=image)
        for i, image in enumerate(images)
    ]


def _pool_frames(count: int = 6, **kwargs: bool) -> list[ExtractedFrame]:
    return _frames([_pool_image(**kwargs) for _ in range(count)])


def _ball(x: float, y: float, confidence: float = 0.6) -> Detection:
    return Detection((x, y, x + BALL_SIZE, y + BALL_SIZE), confidence, CanonicalRole.BALL, "ball")


def _player(box: tuple[float, float, float, float]) -> Detection:
    return Detection(box, 0.9, CanonicalRole.PLAYER, "White team")


class _ScriptedDetector(BaseObjectDetector):
    """Returns ``frame_boxes[i]`` on the i-th call."""

    def __init__(self, frame_boxes: dict[int, list[Detection]]) -> None:
        self._frame_boxes = frame_boxes
        self._idx = 0

    def provider_info(self) -> dict[str, str]:
        return {"provider": "synthetic", "model": "test"}

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        detections = self._frame_boxes.get(self._idx, [])
        self._idx += 1
        return detections


def _sighting(
    frame_index: int,
    x: float,
    y: float,
    confidence: float = 0.6,
    in_water: bool | None = None,
) -> BallSighting:
    return BallSighting(
        frame_index,
        10.0 + frame_index * STEP_SEC,
        (x, y, x + BALL_SIZE, y + BALL_SIZE),
        confidence,
        in_water,
    )


def _reasons(tracking: TrackingResult, role: str) -> list[str | None]:
    return [det.reject_reason for det in tracking.all_detections if det.role == role]


# ------------------------------------------------------------------------ camera motion


def test_affine_helpers_compose_and_invert() -> None:
    warp = (1.1, 0.05, -12.0, -0.05, 1.1, 4.0)

    assert compose(warp, invert(warp)) == pytest.approx(IDENTITY)
    assert apply(compose((1, 0, 5, 0, 1, 0), (2, 0, 0, 0, 2, 0)), (1.0, 1.0)) == (7.0, 2.0)
    assert invert((0.0, 0.0, 1.0, 0.0, 0.0, 1.0)) is None


def test_reference_transforms_undo_a_cumulative_pan() -> None:
    pan_left = (1.0, 0.0, -35.0, 0.0, 1.0, 0.0)
    warps = [
        FrameWarp(0, 0.0, None),
        FrameWarp(1, 0.25, pan_left),
        FrameWarp(2, 0.5, pan_left),
        FrameWarp(3, 0.75, (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)),  # degenerate: no motion
    ]

    transforms = reference_transforms(warps)

    assert transforms[0] == IDENTITY
    assert apply(transforms[2], (10.0, 5.0)) == pytest.approx((80.0, 5.0))
    assert apply(transforms[3], (10.0, 5.0)) == pytest.approx((80.0, 5.0))


# ------------------------------------------------------------------------- world-static


def test_synthetic_static_cone_is_world_static_and_the_moving_ball_survives() -> None:
    cone = [_sighting(i, CONE[0], CONE[1], confidence=0.9) for i in range(5)]
    ball = [_sighting(i, 100.0 + 25.0 * i, 250.0) for i in range(5)]

    reasons = static_reject_reasons(cone + ball, {}, SPEC)

    assert reasons[:5] == [RejectReason.WORLD_STATIC] * 5
    assert reasons[5:] == [None] * 5


def test_two_sightings_far_apart_in_time_are_world_static() -> None:
    first, late = _sighting(0, 50.0, 50.0), _sighting(9, 51.0, 50.0)

    assert static_reject_reasons([first, late], {}, SPEC) == [RejectReason.WORLD_STATIC] * 2


def test_a_ball_held_briefly_is_not_world_static() -> None:
    held = [_sighting(i, 200.0 + i, 250.0) for i in range(3)]

    assert static_reject_reasons(held, {}, SPEC) == [None] * 3


def test_outside_the_water_two_sightings_already_reject_but_a_ball_in_flight_survives() -> None:
    deck = [_sighting(i, 300.0, 120.0, in_water=False) for i in (2, 3)]
    flight = [_sighting(i, 100.0 + 60.0 * i, 40.0, in_water=False) for i in range(4)]
    wet = [_sighting(i, 400.0, 250.0, in_water=True) for i in (2, 3)]

    reasons = static_reject_reasons(deck + flight + wet, {}, SPEC)

    assert reasons[:2] == [RejectReason.OUTSIDE_WATER] * 2
    assert reasons[2:] == [None] * 6


def test_panning_camera_static_cone_is_rejected_only_with_motion_compensation() -> None:
    shift = 35.0
    pan_left = (1.0, 0.0, -shift, 0.0, 1.0, 0.0)
    cone = [_sighting(i, 500.0 - shift * i, 120.0, confidence=0.9) for i in range(5)]
    warps = [FrameWarp(i, 10.0 + i * STEP_SEC, pan_left if i else None) for i in range(5)]

    compensated = static_reject_reasons(cone, reference_transforms(warps), SPEC)
    raw = static_reject_reasons(cone, {}, SPEC)

    assert compensated == [RejectReason.WORLD_STATIC] * 5
    assert raw == [None] * 5


def test_tracker_rejects_a_static_cone_under_a_real_camera_pan() -> None:
    rng = np.random.default_rng(7)
    background = np.zeros((FRAME_H, FRAME_W, 3), dtype=np.uint8)
    for _ in range(120):
        center = (int(rng.integers(10, FRAME_W - 10)), int(rng.integers(10, FRAME_H - 10)))
        cv2.circle(background, center, 4, (200, 200, 200), -1)
    shift = 30
    images, boxes = [], {}
    for i in range(6):
        matrix = np.float32([[1, 0, -shift * i], [0, 1, 0]])
        images.append(cv2.warpAffine(background, matrix, (FRAME_W, FRAME_H)))
        cone = _ball(480.0 - shift * i, 120.0, confidence=0.9)
        ball = _ball(100.0 + 20.0 * i - shift * i, 250.0, confidence=0.6)
        boxes[i] = [cone, ball]

    tracking = BoTSortTracker().track_window_with_scene(
        _frames(images), _ScriptedDetector(boxes), scene_filter=SceneFilter(ball=SPEC)
    )

    assert all(det.confidence == 0.6 for det in tracking.ball_detections)
    assert len(tracking.ball_detections) == 6
    cones = [d for d in tracking.all_detections if d.role == "ball" and d.confidence == 0.9]
    assert {d.reject_reason for d in cones} == {RejectReason.WORLD_STATIC}
    assert tracking.frame_warps[1].warp is not None
    assert tracking.frame_warps[1].warp[2] == pytest.approx(-shift, abs=2.0)


# ---------------------------------------------------------------------------- selection


def test_selection_prefers_the_ball_consistent_with_the_previous_one() -> None:
    sightings = [
        _sighting(0, 100.0, 100.0, confidence=0.8),
        _sighting(1, 105.0, 100.0, confidence=0.6),
        _sighting(1, 500.0, 300.0, confidence=0.7),  # decoy far from the previous ball
    ]

    reasons = select_balls(sightings, [None] * 3, {}, spec=SPEC, diagonal=734.0, max_per_frame=1)

    assert reasons == [None, None, RejectReason.NOT_SELECTED]


def test_selection_without_a_recent_ball_falls_back_to_confidence() -> None:
    sightings = [
        _sighting(0, 100.0, 100.0, confidence=0.8),
        _sighting(9, 105.0, 100.0, confidence=0.6),
        _sighting(9, 500.0, 300.0, confidence=0.7),
    ]

    reasons = select_balls(sightings, [None] * 3, {}, spec=SPEC, diagonal=734.0, max_per_frame=1)

    assert reasons == [None, RejectReason.NOT_SELECTED, None]


def test_selection_ranks_a_single_frame_candidate_outside_the_water_lower() -> None:
    """#204 step 2 (event_043): a deck cone at 0.71 must not beat the real ball at 0.55."""
    sightings = [
        _sighting(0, 300.0, 100.0, confidence=0.71, in_water=False),
        _sighting(0, 200.0, 250.0, confidence=0.55, in_water=True),
        _sighting(1, 300.0, 40.0, confidence=0.6, in_water=False),  # alone: a ball in flight
    ]

    reasons = select_balls(sightings, [None] * 3, {}, spec=SPEC, diagonal=734.0, max_per_frame=1)

    assert reasons == [RejectReason.NOT_SELECTED, None, None]


def test_tracker_prefers_the_ball_in_the_water_over_a_more_confident_deck_cone() -> None:
    boxes = {0: [_ball(300.0, 100.0, 0.71), _ball(200.0, 250.0, 0.55)]}

    tracking = BoTSortTracker().track_window_with_scene(
        _pool_frames(1), _ScriptedDetector(boxes), scene_filter=SceneFilter(SPEC, WATER)
    )

    assert [d.confidence for d in tracking.ball_detections] == [0.55]
    cone = next(d for d in tracking.all_detections if d.confidence == 0.71)
    assert cone.reject_reason == RejectReason.NOT_SELECTED


def test_selection_keeps_rejections_and_can_keep_nothing() -> None:
    sightings = [_sighting(0, 100.0, 100.0), _sighting(0, 200.0, 100.0)]

    kept_none = select_balls(sightings, [None, None], {}, spec=SPEC, diagonal=1.0, max_per_frame=0)
    rejected = select_balls(
        sightings, [RejectReason.WORLD_STATIC, None], {}, spec=SPEC, diagonal=1.0, max_per_frame=1
    )

    assert kept_none == [RejectReason.NOT_SELECTED] * 2
    assert rejected == [RejectReason.WORLD_STATIC, None]


def test_tracker_without_a_scene_filter_keeps_the_most_confident_ball() -> None:
    boxes = {i: [_ball(300.0, 120.0, 0.9), _ball(100.0 + 20 * i, 250.0, 0.6)] for i in range(5)}

    tracking = BoTSortTracker().track_window_with_scene(_pool_frames(5), _ScriptedDetector(boxes))

    assert [d.confidence for d in tracking.ball_detections] == [0.9] * 5
    assert set(_reasons(tracking, "ball")) == {None, RejectReason.NOT_SELECTED}


# --------------------------------------------------------------------------- water mask


def test_water_mask_finds_the_pool_and_judges_balls_and_players() -> None:
    water = build_water_mask(_pool_frames(), WATER)

    assert water is not None
    assert water.source == WaterMaskSource.FRAMES
    assert water.coverage == pytest.approx((FRAME_H - WATERLINE_Y) / FRAME_H, abs=0.03)
    assert water.ring_share((300.0, 250.0, 312.0, 262.0), WATER.ball_ring_scale) == 1.0
    assert water.ring_share((300.0, 40.0, 312.0, 52.0), WATER.ball_ring_scale) == 0.0
    assert water.bottom_band_share((280.0, 200.0, 320.0, 260.0), 0.25) == 1.0
    assert water.bottom_band_share((280.0, 40.0, 320.0, 100.0), 0.25) == 0.0


def test_water_mask_keeps_glare_but_drops_the_sky() -> None:
    water = build_water_mask(_pool_frames(glare=True, sky=True), WATER)

    assert water is not None
    assert water.region_share((20.0, WATERLINE_Y + 10.0, 140.0, 250.0)) == 1.0
    assert water.region_share((0.0, 0.0, FRAME_W, 50.0)) == 0.0


def test_water_mask_is_unusable_without_enough_water() -> None:
    gray = _frames([np.full((FRAME_H, FRAME_W, 3), DECK_BGR, dtype=np.uint8)] * 3)

    assert build_water_mask(gray, WATER) is None
    assert build_water_mask(gray, None) is None
    assert build_water_mask([], WATER) is None


def test_thin_band_on_a_4k_frame_never_collapses_to_an_empty_region() -> None:
    """A 5 px band of a 4K frame is under one 480 px mask pixel; it must still be measured."""
    all_water = WaterMask(np.ones((270, 480), dtype=bool), 3840, 2160, WaterMaskSource.FRAMES)
    far_player = (96.0, 95.0, 120.0, 115.0)

    assert all_water.bottom_band_share(far_player, 0.25) == 1.0
    assert all_water.region_share((-50.0, 10.0, -10.0, 20.0)) == 0.0
    assert all_water.region_share((3850.0, 10.0, 3900.0, 20.0)) == 0.0


def test_pool_roi_takes_precedence_over_the_color_mask() -> None:
    upper_half = ((0.0, 0.0), (1.0, 0.0), (1.0, 0.5), (0.0, 0.5))

    water = build_water_mask(_pool_frames(), WATER, upper_half)

    assert water is not None
    assert water.source == WaterMaskSource.POOL_ROI
    assert water.region_share((0.0, 0.0, FRAME_W, 170.0)) == pytest.approx(1.0, abs=0.01)
    assert water.region_share((0.0, 200.0, FRAME_W, FRAME_H)) == 0.0


def test_spectator_above_the_waterline_is_excluded_and_never_tracked() -> None:
    in_water = (280.0, 200.0, 320.0, 260.0)
    spectator = (100.0, 40.0, 130.0, 100.0)
    boxes = {i: [_player(in_water), _player(spectator)] for i in range(4)}

    tracking = BoTSortTracker().track_window_with_scene(
        _pool_frames(4), _ScriptedDetector(boxes), scene_filter=SceneFilter(SPEC, WATER)
    )

    assert len(tracking.tracklets) == 1
    assert tracking.tracklets[0].observations[0].bbox_xyxy == in_water
    excluded = [d for d in tracking.all_detections if d.suppressed]
    assert {d.bbox_xyxy for d in excluded} == {spectator}
    assert {d.reject_reason for d in excluded} == {RejectReason.OUTSIDE_WATER}


def test_moving_ball_in_water_is_kept_on_every_frame() -> None:
    boxes = {i: [_ball(100.0 + 20.0 * i, 250.0)] for i in range(6)}

    tracking = BoTSortTracker().track_window_with_scene(
        _pool_frames(6), _ScriptedDetector(boxes), scene_filter=SceneFilter(SPEC, WATER)
    )

    assert [d.frame_index for d in tracking.ball_detections] == list(range(6))
    assert tracking.water_mask is not None


def test_deck_ball_seen_twice_is_rejected_as_outside_the_water() -> None:
    boxes = {i: [_ball(300.0, 100.0, 0.9), _ball(100.0 + 20.0 * i, 250.0)] for i in range(2)}

    tracking = BoTSortTracker().track_window_with_scene(
        _pool_frames(2), _ScriptedDetector(boxes), scene_filter=SceneFilter(SPEC, WATER)
    )

    deck = [d for d in tracking.all_detections if d.confidence == 0.9]
    assert {d.reject_reason for d in deck} == {RejectReason.OUTSIDE_WATER}
    assert [d.confidence for d in tracking.ball_detections] == [0.6, 0.6]


# -------------------------------------------------------------------- frameEvidence v2


def _v1_block() -> dict:
    """A v4-era ``frameEvidence`` block: kept balls under ``ball``, no scene evidence."""
    return {
        "schemaVersion": LEGACY_FRAME_EVIDENCE_SCHEMA_VERSION,
        "eventTimeSec": 10.5,
        "pass1Confidence": 0.9,
        "targetBboxNormalized": None,
        "isShot": True,
        "isBallAction": False,
        "isGoalkeeperEvent": False,
        "frameWidth": FRAME_W,
        "frameHeight": FRAME_H,
        "tracks": [],
        "ball": [
            {
                "frameIndex": i,
                "videoTimeSec": 10.0 + i * STEP_SEC,
                "bbox": [1, 2, 3, 4],
                "confidence": 0.5,
            }
            for i in range(3)
        ],
    }


def test_v1_evidence_is_read_by_the_v2_reader() -> None:
    evidence = FrameEvidence.from_dict(_v1_block())

    assert evidence.scene is None
    assert [sample.frame_index for sample in evidence.ball] == [0, 1, 2]
    assert refine_match(evidence).time.refined_time_sec == 10.5
    rewritten = evidence.to_dict()
    assert rewritten["schemaVersion"] == FRAME_EVIDENCE_SCHEMA_VERSION
    assert [c["rejectReason"] for c in rewritten["ballCandidates"]] == [None] * 3
    assert FrameEvidence.from_dict(rewritten).ball == evidence.ball


def _tracking_with_scene() -> TrackingResult:
    boxes = {
        i: [
            _ball(300.0, 100.0, 0.9),
            _ball(100.0 + 20.0 * i, 250.0),
            _player((280.0, 200.0, 320.0, 260.0)),
            _player((100.0, 40.0, 130.0, 100.0)),
        ]
        for i in range(3)
    }
    return BoTSortTracker().track_window_with_scene(
        _pool_frames(3), _ScriptedDetector(boxes), scene_filter=SceneFilter(SPEC, WATER)
    )


def test_v2_evidence_persists_every_candidate_warp_and_excluded_player() -> None:
    tracking = _tracking_with_scene()
    scene = scene_evidence(tracking)
    hint_block = FrameEvidence.from_dict(_v1_block()).hint
    evidence = FrameEvidence(hint_block, FRAME_W, FRAME_H, (), scene.kept_balls, scene)

    restored = FrameEvidence.from_dict(json.loads(json.dumps(evidence.to_dict())))

    assert restored == evidence
    assert len(scene.ball_candidates) == 6
    assert {c.reject_reason for c in scene.ball_candidates} == {None, RejectReason.OUTSIDE_WATER}
    assert [c.sample.confidence for c in scene.ball_candidates if c.reject_reason is None] == [
        0.6
    ] * 3
    assert [w.frame_index for w in scene.frame_warps] == [0, 1, 2]
    assert {c.reject_reason for c in scene.excluded_players} == {RejectReason.OUTSIDE_WATER}
    assert scene.water_mask_source == "FRAMES"


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("rejectReason", "TOO_SHINY", "TOO_SHINY"),
        ("bbox", [1.0, 2.0], "bbox"),
    ],
)
def test_bad_v2_candidates_are_rejected(key: str, value: object, message: str) -> None:
    payload = FrameEvidence.from_dict(_v1_block()).to_dict()
    payload["ballCandidates"][0][key] = value

    with pytest.raises(ValueError, match=message):
        FrameEvidence.from_dict(payload)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("ballCandidates", [None]),
        ("ballCandidates", "abc"),
        ("excludedPlayers", [7]),
        ("schemaVersion", []),
        ("schemaVersion", {}),
        ("schemaVersion", True),
        ("schemaVersion", 2.5),
    ],
)
def test_malformed_v2_blocks_raise_value_error(key: str, value: object) -> None:
    payload = FrameEvidence.from_dict(_v1_block()).to_dict()
    payload[key] = value

    with pytest.raises(ValueError):
        FrameEvidence.from_dict(payload)


def test_bad_v2_warp_is_rejected() -> None:
    payload = FrameEvidence.from_dict(_v1_block()).to_dict()
    payload["frameWarps"] = [{"frameIndex": 0, "videoTimeSec": 10.0, "warp": [1.0, 0.0]}]

    with pytest.raises(ValueError, match="warp"):
        FrameEvidence.from_dict(payload)


def test_candidate_sample_round_trips_its_reason() -> None:
    sample = FrameEvidence.from_dict(_v1_block()).ball[0]
    candidate = CandidateSample(sample, RejectReason.WORLD_STATIC)

    assert CandidateSample.from_dict(candidate.to_dict()) == candidate
    assert SceneEvidence().to_dict()["waterMask"] is None


# ------------------------------------------------------------------------ debug overlay


def test_overlay_labels_rejected_detections_with_their_reason(tmp_path: Path) -> None:
    tracking = _tracking_with_scene()
    frame = _pool_frames(3)[1]

    with_water = write_detection_overlay(tmp_path / "on", 1, frame, tracking, None, None)
    tracking.water_mask = None
    without = write_detection_overlay(tmp_path / "off", 1, frame, tracking, None, None)

    # The water outline is the only difference: it frames the pool from the waterline down.
    diff = np.abs(cv2.imread(str(with_water)).astype(int) - cv2.imread(str(without)).astype(int))
    changed_rows = np.nonzero((diff.max(axis=2) > 40).any(axis=1))[0]
    assert changed_rows.size
    assert abs(int(changed_rows.min()) - WATERLINE_Y) <= 3
    assert int(changed_rows.max()) >= FRAME_H - 3
    rejected = FrameDetection(0, 1.0, (0, 0, 1, 1), 0.5, "ball", "ball", "WORLD_STATIC")
    assert detection_label(rejected) == "ball:ball 0.50 (WORLD_STATIC)"
    assert detection_label(FrameDetection(0, 1.0, (0, 0, 1, 1), 0.5, "x", "player")) == (
        "player:x 0.50"
    )


# --------------------------------------------------------------- settings, hints, profiles


def test_scene_filter_is_on_by_default_and_profiles_own_the_thresholds() -> None:
    assert Settings(_env_file=None).pass2_scene_filter is True
    assert WaterPoloProfile().water_mask_spec is WATER_POLO_WATER_MASK_SPEC
    assert DefaultProfile().water_mask_spec is None
    assert DefaultProfile().ball_filter_spec is DEFAULT_BALL_FILTER_SPEC


def test_pool_roi_hint_is_validated() -> None:
    hints = RuntimeHints.model_validate({"poolRoi": [[0, 0.4], [1, 0.4], [1, 1], [0, 1]]})

    assert hints.pool_roi == [(0.0, 0.4), (1.0, 0.4), (1.0, 1.0), (0.0, 1.0)]
    with pytest.raises(ValidationError, match="at least 3"):
        RuntimeHints(pool_roi=[(0.0, 0.0), (1.0, 1.0)])
    with pytest.raises(ValidationError, match="within"):
        RuntimeHints(pool_roi=[(0.0, 0.0), (1.5, 0.0), (1.0, 1.0)])


def test_pool_roi_cli_value_is_parsed() -> None:
    assert _parse_pool_roi("0,0.4; 1,0.4;1,1") == [(0.0, 0.4), (1.0, 0.4), (1.0, 1.0)]
    for bad in ("0,0.4;1", "a,b;1,1;0,1", "0,1,2;1,1;0,1"):
        with pytest.raises(argparse.ArgumentTypeError):
            _parse_pool_roi(bad)


# ----------------------------------------------------------------- orchestrator wiring


class _PoolFFmpeg(MockFFmpegClient):
    """Pass 2 windows showing a pool below a gray deck."""

    def extract_window_frames(self, video_path, center_sec, **kwargs):
        return [ExtractedFrame(i, center_sec + (i - 1) * STEP_SEC, _pool_image()) for i in range(3)]


class _SpectatorDetector(MockDetector):
    """The standard in-water player plus a spectator standing on the deck."""

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        return [
            Detection((288.0, 126.0, 352.0, 234.0), 0.91, CanonicalRole.PLAYER, "White team"),
            Detection((40.0, 20.0, 80.0, 100.0), 0.91, CanonicalRole.PLAYER, "White team"),
        ]


def _pool_run(request: AnalyzeJobRequest, tmp_path: Path, **overrides) -> dict:
    _, debug_dir = _run(
        request, tmp_path, ffmpeg=_PoolFFmpeg(), detector=_SpectatorDetector(), **overrides
    )
    return _event_json(debug_dir, 1)["frameEvidence"]


def test_pipeline_excludes_spectators_and_persists_the_scene(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    evidence = _pool_run(sample_job_request, tmp_path)

    assert evidence["waterMask"]["source"] == "FRAMES"
    assert {p["rejectReason"] for p in evidence["excludedPlayers"]} == {"OUTSIDE_WATER"}
    assert len(evidence["tracks"]) == 1


def test_pipeline_scene_filter_can_be_switched_off(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    evidence = _pool_run(sample_job_request, tmp_path, pass2_scene_filter=False)

    assert evidence["waterMask"] is None
    assert evidence["excludedPlayers"] == []
    assert len(evidence["tracks"]) == 2


def test_pipeline_uses_the_pool_roi_hint(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    hints = RuntimeHints(pool_roi=[(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)])
    request = sample_job_request.model_copy(update={"runtime_hints": hints})

    evidence = _pool_run(request, tmp_path)

    assert evidence["waterMask"] == {"source": "POOL_ROI", "coverage": 1.0}
    assert evidence["excludedPlayers"] == []
