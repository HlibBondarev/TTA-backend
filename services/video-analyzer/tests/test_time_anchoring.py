"""Tests for #205: Pass 2 role windows, ball-release time anchoring and full-window team votes."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import cv2
import numpy as np
import pytest

from tests.support import find_definition, make_candidate, make_context, prompt_code_for
from tests.test_orchestrator_and_api import MockDetector, MockFFmpegClient, _orchestrator_with
from video_analyzer.config import Settings
from video_analyzer.detectors.base import CanonicalRole, Detection
from video_analyzer.media.ffmpeg_client import ExtractedFrame, VideoChunk
from video_analyzer.pass1.gemini_client import BasePass1Analyzer
from video_analyzer.pass1.models import Pass1ChunkResult, Pass1RawEvent
from video_analyzer.pass2.actor_matcher import ActorMatcher
from video_analyzer.pass2.crop_filters import CropSelectionContext
from video_analyzer.pass2.crop_selector import CropSelector
from video_analyzer.pass2.refined_matching import (
    DEFAULT_SEARCH_WINDOW,
    TIME_SOURCE_BALL_RELEASE,
    TIME_SOURCE_PASS1,
    FrameEvidence,
    TimeRefinement,
)
from video_analyzer.pass2.team_classifier import TEAM_VOTE_MIXED, TeamClass
from video_analyzer.pass2.time_anchoring import anchor_event_time, event_hint
from video_analyzer.pass2.tracker import FrameDetection, Tracklet, TrackletObservation
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport import AnalysisContext, DefaultProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import Pass2Window, WaterPoloProfile

FRAME_W, FRAME_H = 400, 300
STEP_SEC = 0.25
PASS1_TIME = 39.0
RELEASE_TIME = 37.0
SHOT_WINDOW = Pass2Window(4.0, 1.5)
DEFAULT_HALF_SEC = 2.5
PLAYER_BOX = (150.0, 90.0, 250.0, 210.0)
HINT = [150 / FRAME_W, 90 / FRAME_H, 250 / FRAME_W, 210 / FRAME_H]
HELD_BALL = (195.0, 100.0)


def _times(start: float, end: float) -> list[float]:
    count = round((end - start) / STEP_SEC)
    return [start + STEP_SEC * index for index in range(count + 1)]


def _frame_index(time_sec: float) -> int:
    return round(time_sec / STEP_SEC)


def _ball(
    time_sec: float, center: tuple[float, float], reject_reason: str | None = None
) -> FrameDetection:
    x, y = center
    return FrameDetection(
        _frame_index(time_sec),
        time_sec,
        (x - 4.0, y - 4.0, x + 4.0, y + 4.0),
        0.8,
        "ball",
        "ball",
        reject_reason=reject_reason,
    )


def _shot_ball(release_time: float = RELEASE_TIME) -> list[FrameDetection]:
    """Ball held at the shooter's head, then flying right fast after ``release_time``."""
    balls = []
    for time_sec in _times(PASS1_TIME - SHOT_WINDOW.before_sec, PASS1_TIME + SHOT_WINDOW.after_sec):
        flight = max(0.0, time_sec - release_time)
        balls.append(_ball(time_sec, (HELD_BALL[0] + flight * 400.0, HELD_BALL[1])))
    return balls


def _shot_candidate(
    context: AnalysisContext | None = None, name: str = "Shot on Goal", is_positive: bool = True
):
    context = context or make_context()
    return context, make_candidate(context, name, is_positive, bbox=list(HINT), time_sec=PASS1_TIME)


def _shot_hint(
    window: Pass2Window | None = SHOT_WINDOW, name: str = "Shot on Goal", is_positive: bool = True
):
    context, candidate = _shot_candidate(name=name, is_positive=is_positive)
    return event_hint(candidate, context.profile, window)


# ---------------------------------------------------------------------- role window selection


@pytest.mark.parametrize(
    "definition_id",
    [
        wp.SHOT_ON_GOAL,
        wp.MISSED_SHOT,
        wp.SHOT_BLOCKED,
        wp.GOAL,
        wp.GOAL_CONCEDED,
        wp.OWN_GOAL,
        wp.PENALTY_MISSED,
    ],
)
def test_shot_class_events_and_goals_use_the_asymmetric_role_window(definition_id) -> None:
    default = Pass2Window.symmetric(DEFAULT_HALF_SEC)

    window = WaterPoloProfile().pass2_window(definition_id, default)

    assert window == SHOT_WINDOW
    assert window.span_sec == pytest.approx(5.5)
    assert window.center_offset_sec == pytest.approx(-1.25)


@pytest.mark.parametrize("definition_id", [wp.STEAL, wp.KEY_PASS, wp.TURNOVER, wp.EXCLUSION])
def test_other_events_keep_the_symmetric_job_window(definition_id) -> None:
    default = Pass2Window.symmetric(3.0)

    assert WaterPoloProfile().pass2_window(definition_id, default) == default


def test_a_profile_without_role_windows_always_uses_the_default() -> None:
    default = Pass2Window.symmetric(DEFAULT_HALF_SEC)

    assert DefaultProfile().pass2_window(wp.SHOT_ON_GOAL, default) == default


def test_pass2_window_round_trips_through_its_dict() -> None:
    assert Pass2Window.from_dict(SHOT_WINDOW.to_dict()) == SHOT_WINDOW
    assert Pass2Window.symmetric(2.5).center_offset_sec == 0.0


def test_a_save_is_never_timed_at_a_ball_release_although_it_is_a_shot() -> None:
    context, save = _shot_candidate(name="Save")
    window = context.profile.pass2_window(wp.SAVE, Pass2Window.symmetric(DEFAULT_HALF_SEC))

    hint = event_hint(save, context.profile, window)
    refinement = anchor_event_time(hint, _shot_ball(), FRAME_W, FRAME_H)

    assert save.definition.is_shot is True
    assert hint.is_shot is False
    assert hint.refines_time is False
    assert window == Pass2Window.symmetric(DEFAULT_HALF_SEC)
    assert refinement == TimeRefinement.at_pass1(hint)


@pytest.mark.parametrize(
    ("name", "is_positive"),
    [("Shot on Goal", True), ("Shot Blocked", False), ("Goal", False), ("Penalty Missed", False)],
)
def test_the_other_shots_still_follow_the_ball_release(name: str, is_positive: bool) -> None:
    assert _shot_hint(name=name, is_positive=is_positive).is_shot is True


# ------------------------------------------------------------------------ time anchoring


def test_anchoring_finds_the_release_inside_the_role_window() -> None:
    anchor = anchor_event_time(_shot_hint(), _shot_ball(), FRAME_W, FRAME_H)

    assert anchor.source == TIME_SOURCE_BALL_RELEASE
    assert anchor.refined_time_sec == pytest.approx(RELEASE_TIME)
    assert anchor.pass1_time_sec == PASS1_TIME
    assert anchor.window == SHOT_WINDOW


def test_a_blocked_shot_is_anchored_at_its_release_like_any_other_shot() -> None:
    context, candidate = _shot_candidate(name="Shot Blocked", is_positive=False)
    hint = event_hint(candidate, context.profile, SHOT_WINDOW)

    anchor = anchor_event_time(hint, _shot_ball(), FRAME_W, FRAME_H)

    assert candidate.definition.is_shot is False, "the seeded flag stays as it is"
    assert hint.is_shot is True, "the actor matching uses the shot weights"
    assert hint.is_ball_action is False
    assert hint.refines_time is True
    assert anchor.source == TIME_SOURCE_BALL_RELEASE
    assert anchor.refined_time_sec == pytest.approx(RELEASE_TIME)


def test_a_profile_without_shot_actions_keeps_the_pass1_time_of_a_blocked_shot() -> None:
    _, candidate = _shot_candidate(name="Shot Blocked", is_positive=False)

    hint = event_hint(candidate, DefaultProfile(), SHOT_WINDOW)

    assert hint.refines_time is False


def test_symmetric_window_misses_a_release_before_its_start() -> None:
    # Released 2.75 s before the Pass 1 time: +-2.5 s only sees the ball already in flight, so
    # no speed increase is observed; the role window also sees it held before the release.
    release = PASS1_TIME - 2.75
    ball = _shot_ball(release)

    role = anchor_event_time(_shot_hint(), ball, FRAME_W, FRAME_H)
    symmetric = anchor_event_time(
        _shot_hint(Pass2Window.symmetric(DEFAULT_HALF_SEC)), ball, FRAME_W, FRAME_H
    )

    assert role.source == TIME_SOURCE_BALL_RELEASE
    assert role.refined_time_sec == pytest.approx(release)
    assert symmetric.source == TIME_SOURCE_PASS1


def test_anchoring_falls_back_to_the_pass1_time_without_a_release() -> None:
    still = [_ball(t, HELD_BALL) for t in _times(35.0, 40.5)]

    anchor = anchor_event_time(_shot_hint(), still, FRAME_W, FRAME_H)

    assert anchor.source == TIME_SOURCE_PASS1
    assert anchor.refined_time_sec == PASS1_TIME


def test_anchoring_falls_back_to_the_pass1_time_without_ball_detections() -> None:
    anchor = anchor_event_time(_shot_hint(), [], FRAME_W, FRAME_H)

    assert anchor == TimeRefinement(PASS1_TIME, PASS1_TIME, TIME_SOURCE_PASS1, SHOT_WINDOW)


def test_anchoring_ignores_balls_the_scene_filter_rejected() -> None:
    rejected = [
        _ball(b.video_time_sec, (b.bbox_xyxy[0] + 4.0, HELD_BALL[1]), "WORLD_STATIC")
        for b in _shot_ball()
    ]

    anchor = anchor_event_time(_shot_hint(), rejected, FRAME_W, FRAME_H)

    assert anchor.source == TIME_SOURCE_PASS1


def test_disabled_anchoring_keeps_the_pass1_time() -> None:
    anchor = anchor_event_time(_shot_hint(), _shot_ball(), FRAME_W, FRAME_H, enabled=False)

    assert anchor.source == TIME_SOURCE_PASS1
    assert anchor.refined_time_sec == PASS1_TIME


def test_events_without_ball_action_are_never_anchored() -> None:
    hint = _shot_hint(Pass2Window.symmetric(DEFAULT_HALF_SEC), name="Steal")

    anchor = anchor_event_time(hint, _shot_ball(), FRAME_W, FRAME_H)

    assert hint.refines_time is False
    assert anchor.source == TIME_SOURCE_PASS1


def test_time_anchoring_is_on_by_default_and_independent_of_refined_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PASS2_TIME_ANCHORING", raising=False)
    monkeypatch.delenv("PASS2_REFINED_ACTOR_MATCHING", raising=False)

    defaults = Settings(_env_file=None)
    assert defaults.pass2_time_anchoring is True
    assert defaults.pass2_refined_actor_matching is True

    monkeypatch.setenv("PASS2_REFINED_ACTOR_MATCHING", "false")
    refinement_off = Settings(_env_file=None)
    assert refinement_off.pass2_time_anchoring is True
    assert refinement_off.pass2_refined_actor_matching is False

    monkeypatch.setenv("PASS2_TIME_ANCHORING", "false")
    monkeypatch.delenv("PASS2_REFINED_ACTOR_MATCHING")
    anchoring_off = Settings(_env_file=None)
    assert anchoring_off.pass2_time_anchoring is False
    assert anchoring_off.pass2_refined_actor_matching is True


# ------------------------------------------------------------- matcher on the anchored time


def _moving_shooter() -> Tracklet:
    """The shooter is at the Pass 1 box at the release, then swims away to the right."""
    observations = []
    for time_sec in _times(35.0, 40.5):
        shift = max(0.0, time_sec - RELEASE_TIME) * 120.0
        box = (PLAYER_BOX[0] + shift, PLAYER_BOX[1], PLAYER_BOX[2] + shift, PLAYER_BOX[3])
        observations.append(
            TrackletObservation(_frame_index(time_sec), time_sec, box, 0.9, "White team")
        )
    return Tracklet(1, observations)


def _match(anchor: TimeRefinement | None, **kwargs):
    context, candidate = _shot_candidate()
    return ActorMatcher(**kwargs).match_detailed(
        candidate,
        [_moving_shooter()],
        context,
        FRAME_W,
        FRAME_H,
        ball_detections=_shot_ball(),
        collect_frame_evidence=True,
        time_anchor=anchor,
    )


def _release_anchor() -> TimeRefinement:
    return anchor_event_time(_shot_hint(), _shot_ball(), FRAME_W, FRAME_H)


def test_anchoring_recentres_the_single_frame_matcher_with_refinement_off() -> None:
    unanchored = _match(None)
    anchored = _match(_release_anchor())

    assert unanchored.matched is None  # at 39.0 s the shooter has left the Pass 1 box
    assert anchored.refined is None  # PASS2_REFINED_ACTOR_MATCHING stays off
    assert anchored.matched is not None
    assert anchored.matched.tracklet.track_id == 1
    assert anchored.matched.nearest_observation.video_time_sec == pytest.approx(RELEASE_TIME)
    assert anchored.breakdowns[0].time_penalty == 0.0


def test_ball_sub_window_follows_the_anchored_time() -> None:
    # The window is [t - 1.0 s, t + 0.5 s]; samples are 0.25 s apart.
    expected = len(_times(RELEASE_TIME - 1.0, RELEASE_TIME + 0.5))

    anchored = _match(_release_anchor())

    assert anchored.ball_detections_in_window == expected
    assert anchored.breakdowns[0].ball_bonus > 0.0


def test_frame_evidence_records_the_pass1_and_anchored_times() -> None:
    evidence = _match(_release_anchor()).frame_evidence

    assert evidence is not None
    payload = json.loads(json.dumps(evidence.to_dict()))
    assert payload["pass1TimeSec"] == PASS1_TIME
    assert payload["anchoredTimeSec"] == pytest.approx(RELEASE_TIME)
    assert payload["timeSource"] == TIME_SOURCE_BALL_RELEASE
    assert payload["pass2Window"] == {"beforeSec": 4.0, "afterSec": 1.5}
    restored = FrameEvidence.from_dict(payload)
    assert restored.anchor == evidence.anchor
    assert restored.hint.window == SHOT_WINDOW


def test_frame_evidence_without_an_anchor_has_no_anchor_keys() -> None:
    evidence = _match(None).frame_evidence

    assert evidence is not None
    payload = evidence.to_dict()
    assert "anchoredTimeSec" not in payload
    assert payload["pass2Window"] is None
    assert FrameEvidence.from_dict(payload).hint.search_window == DEFAULT_SEARCH_WINDOW


def test_refined_matching_reuses_the_same_role_window_search() -> None:
    result = _match(_release_anchor(), refinement_enabled=True)

    assert result.refined is not None
    assert result.refined.time == _release_anchor()


# --------------------------------------------------------- full-window team classification


def _late_switch_tracklet() -> Tracklet:
    """A track active at 35.0-37.8 s whose last observation carries the wrong label."""
    times = _times(35.0, 37.75)
    labels = ["White team"] * (len(times) - 1) + ["Blue team"]
    return Tracklet(
        4,
        [
            TrackletObservation(_frame_index(t), t, PLAYER_BOX, 0.9, label)
            for t, label in zip(times, labels, strict=True)
        ],
    )


@pytest.mark.parametrize("event_time", [35.0, 37.75, PASS1_TIME])
def test_team_class_is_identical_for_event_times_at_either_end_of_the_span(event_time) -> None:
    context, candidate = _shot_candidate()
    anchor = TimeRefinement(PASS1_TIME, event_time, TIME_SOURCE_BALL_RELEASE, SHOT_WINDOW)

    result = ActorMatcher().match_detailed(
        candidate, [_late_switch_tracklet()], context, FRAME_W, FRAME_H, time_anchor=anchor
    )

    team = result.breakdowns[0].team_evidence
    assert team.team_class is TeamClass.TRACKED
    assert team.observation_count == len(_late_switch_tracklet().observations)


def test_matching_and_frame_evidence_share_one_team_result() -> None:
    labels = ["White team"] * 3 + ["Blue team"] * 2
    split = Tracklet(
        5,
        [
            TrackletObservation(_frame_index(t), t, PLAYER_BOX, 0.9, label)
            for t, label in zip(_times(38.0, 39.0), labels, strict=True)
        ],
    )
    context, candidate = _shot_candidate()

    result = ActorMatcher().match_detailed(
        candidate, [split], context, FRAME_W, FRAME_H, collect_frame_evidence=True
    )

    team = result.breakdowns[0].team_evidence
    assert result.frame_evidence is not None
    track = result.frame_evidence.tracks[0]
    assert team.diagnostics == (TEAM_VOTE_MIXED,)
    assert track.team_class is team.team_class
    assert track.tracked_share == team.tracked_share
    assert track.opponent_share == team.opponent_share
    assert track.diagnostics == (TEAM_VOTE_MIXED,)
    assert track.to_dict()["diagnostics"] == [TEAM_VOTE_MIXED]


# --------------------------------------------------------------------- crop selection window


def test_crop_selection_prefers_crops_near_the_anchored_time() -> None:
    frames = [
        ExtractedFrame(_frame_index(t), t, np.full((300, 400, 3), 128, dtype=np.uint8))
        for t in _times(35.0, 40.5)
    ]
    tracklet = Tracklet(
        1,
        [TrackletObservation(f.index, f.video_time_sec, PLAYER_BOX, 0.9, "x") for f in frames],
    )
    context = CropSelectionContext(
        event_time_sec=RELEASE_TIME, geometry=make_context().profile.cap_zone_geometry
    )

    selected = CropSelector().select_and_build_sheet(
        tracklet, frames, max_crops=4, selection_context=context
    )

    assert selected is not None
    assert all(abs(c.video_time_sec - RELEASE_TIME) <= 1.0 for c in selected.crops)


# -------------------------------------------------------------------- orchestrator wiring


CODE_SHOT = prompt_code_for("Shot on Goal")
CODE_STEAL = prompt_code_for("Steal")
SHOT_TIME = 60.0
STEAL_TIME = 120.0
STATUS_SELECTED = "selected"


class _ShotAndStealPass1(BasePass1Analyzer):
    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        return Pass1ChunkResult(
            time_anchors=[],
            period_events=[
                Pass1RawEvent(
                    time_sec=SHOT_TIME,
                    prompt_code=CODE_SHOT,
                    period_number=1,
                    actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65],
                    confidence=0.9,
                ),
                Pass1RawEvent(
                    time_sec=STEAL_TIME,
                    prompt_code=CODE_STEAL,
                    period_number=1,
                    actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65],
                    confidence=0.9,
                ),
            ],
        )


class _WindowFFmpeg(MockFFmpegClient):
    """Pass 2 windows at 4 fps that stamp their frame number into pixel (0, 0)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def extract_window_frames(self, video_path, center_sec, **kwargs):
        half = kwargs["half_window_sec"]
        self.calls.append({"center_sec": center_sec, "half_window_sec": half})
        start = center_sec - half
        frames = []
        for index in range(round(2 * half / STEP_SEC) + 1):
            image = np.zeros((720, 1280, 3), dtype=np.uint8)
            cv2.putText(image, "7", (630, 310), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3)
            image[0, 0, 0] = index
            frames.append(ExtractedFrame(index, start + index * STEP_SEC, image))
        return frames


class _ShooterDetector(MockDetector):
    """A still player at the Pass 1 box holding the ball until frame 5, then a fast shot.

    The ball is seen for three frames of flight and then leaves the picture.
    """

    RELEASE_FRAME = 5
    FLIGHT_FRAMES = 3

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        h, w = frame_bgr.shape[:2]
        index = int(frame_bgr[0, 0, 0])
        player = Detection(
            (0.45 * w, 0.35 * h, 0.55 * w, 0.65 * h), 0.91, CanonicalRole.PLAYER, "White"
        )
        flight = index - self.RELEASE_FRAME
        if flight > self.FLIGHT_FRAMES:
            return [player]
        bx, by = 0.5 * w + max(0, flight) * 0.08 * w, 0.37 * h
        return [
            player,
            Detection((bx - 6, by - 6, bx + 6, by + 6), 0.8, CanonicalRole.BALL, "Ball"),
        ]


def _wired_run(
    request: AnalyzeJobRequest, tmp_path: Path, **settings
) -> tuple[_WindowFFmpeg, Path]:
    ffmpeg = _WindowFFmpeg()
    orchestrator = _orchestrator_with(
        tmp_path,
        ffmpeg=ffmpeg,
        pass1=_ShotAndStealPass1(),
        detector=_ShooterDetector(),
        # The held ball is perfectly still, which the #204 world-static rule would remove.
        pass2_scene_filter=False,
        **settings,
    )
    orchestrator.run(request, debug_dir=tmp_path / "debug")
    return ffmpeg, tmp_path / "debug"


def _record(debug_dir: Path, index: int) -> dict:
    return json.loads((debug_dir / f"event_{index:03d}_pass2.json").read_text(encoding="utf-8"))


def test_pipeline_extracts_the_role_window_and_logs_the_frame_delta(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="video_analyzer.pipeline.orchestrator"):
        ffmpeg, debug_dir = _wired_run(sample_job_request, tmp_path)

    shot, steal = sorted(ffmpeg.calls, key=lambda call: call["center_sec"])
    assert shot["center_sec"] == pytest.approx(SHOT_TIME - 1.25)
    assert shot["half_window_sec"] == pytest.approx(2.75)
    assert steal["center_sec"] == pytest.approx(STEAL_TIME)
    assert steal["half_window_sec"] == pytest.approx(DEFAULT_HALF_SEC)
    logged = [r.getMessage() for r in caplog.records if "role window" in r.getMessage()]
    assert len(logged) == 1
    assert "[-4.0s, +1.5s]" in logged[0]
    assert "+2 vs. the +-2.5s default" in logged[0]
    assert _record(debug_dir, 1)["frameEvidence"]["pass2Window"] == SHOT_WINDOW.to_dict()
    assert _record(debug_dir, 2)["frameEvidence"]["pass2Window"] == {
        "beforeSec": DEFAULT_HALF_SEC,
        "afterSec": DEFAULT_HALF_SEC,
    }


def test_pipeline_anchors_the_shot_without_refined_matching(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    _, debug_dir = _wired_run(sample_job_request, tmp_path, pass2_refined_actor_matching=False)

    payload = _record(debug_dir, 1)
    evidence = payload["frameEvidence"]
    release = SHOT_TIME - 4.0 + _ShooterDetector.RELEASE_FRAME * STEP_SEC
    assert evidence["timeSource"] == TIME_SOURCE_BALL_RELEASE
    assert evidence["pass1TimeSec"] == SHOT_TIME
    assert evidence["anchoredTimeSec"] == pytest.approx(release)
    assert "refinedMatch" not in payload
    assert payload["matchedTracklet"]["teamDiagnostics"] == []
    crop_times = [
        c["videoTimeSec"] for c in payload["cropObservations"] if c["status"] == STATUS_SELECTED
    ]
    assert crop_times
    assert all(abs(t - release) <= 1.0 for t in crop_times)


def test_pipeline_keeps_the_pass1_time_when_anchoring_is_off(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    _, debug_dir = _wired_run(sample_job_request, tmp_path, pass2_time_anchoring=False)

    evidence = _record(debug_dir, 1)["frameEvidence"]
    assert evidence["timeSource"] == TIME_SOURCE_PASS1
    assert evidence["anchoredTimeSec"] == SHOT_TIME


def test_find_definition_resolves_the_shot_used_by_the_wiring_tests() -> None:
    assert find_definition(make_context(), "Shot on Goal", True).is_shot is True
