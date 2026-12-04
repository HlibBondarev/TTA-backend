"""Tests for #183 event-time refinement, multi-frame matching and ball-carrier evidence."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.config import Settings
from video_analyzer.pass2.actor_matcher import ActorMatcher
from video_analyzer.pass2.refined_matching import (
    DEFAULT_SEARCH_WINDOW,
    FRAME_EVIDENCE_SCHEMA_VERSION,
    MIN_REFINED_SCORE,
    TIME_SOURCE_BALL_RELEASE,
    TIME_SOURCE_PASS1,
    BoxSample,
    EventHint,
    FrameEvidence,
    TrackEvidence,
    refine_event_time,
    refine_match,
)
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.tracker import FrameDetection, Tracklet, TrackletObservation
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import Pass2Window, WaterPoloProfile

FRAME_W, FRAME_H = 400, 300
EVENT_TIME = 20.0
STEP_SEC = 0.25
SHOOTER_BOX = (100.0, 100.0, 140.0, 180.0)
NEIGHBOUR_BOX = (200.0, 100.0, 240.0, 180.0)
NEIGHBOUR_HINT = (200 / FRAME_W, 100 / FRAME_H, 240 / FRAME_W, 180 / FRAME_H)
BALL_SIZE = 8.0
HELD_BALL_X = 120.0
HELD_BALL_Y = 110.0
RELEASE_TIME = 20.5
SHOOTER_ID = 1
NEIGHBOUR_ID = 2


def _frame(time_sec: float) -> int:
    return round(time_sec / STEP_SEC)


def _times(start: float, end: float) -> list[float]:
    return [_frame_time(index) for index in range(_frame(start), _frame(end) + 1)]


def _frame_time(index: int) -> float:
    return index * STEP_SEC


def _sample(time_sec: float, box: tuple[float, float, float, float]) -> BoxSample:
    return BoxSample(_frame(time_sec), time_sec, box, 0.9)


def _ball_box(x: float, y: float) -> tuple[float, float, float, float]:
    return (x, y, x + BALL_SIZE, y + BALL_SIZE)


SHOT_WINDOW = Pass2Window(4.0, 1.5)


def _ball_path(
    release_time: float = RELEASE_TIME, start: float = EVENT_TIME - 2.5
) -> tuple[BoxSample, ...]:
    """Ball held by the shooter, then flying right fast after ``release_time``."""
    samples = []
    for time_sec in _times(start, EVENT_TIME + 2.5):
        flight = max(0.0, time_sec - release_time)
        samples.append(_sample(time_sec, _ball_box(HELD_BALL_X + flight * 400.0, HELD_BALL_Y)))
    return tuple(samples)


def _track(
    track_id: int,
    box: tuple[float, float, float, float],
    team: TeamClass = TeamClass.TRACKED,
    goalkeeper: bool = False,
) -> TrackEvidence:
    samples = tuple(_sample(t, box) for t in _times(EVENT_TIME - 2.5, EVENT_TIME + 2.5))
    return TrackEvidence(track_id, samples, team, 1.0, goalkeeper)


def _hint(**changes: object) -> EventHint:
    base = EventHint(
        event_time_sec=EVENT_TIME,
        pass1_confidence=0.9,
        target_bbox_normalized=NEIGHBOUR_HINT,
        is_shot=True,
        is_ball_action=False,
        is_goalkeeper_event=False,
    )
    return replace(base, **changes)


def _evidence(
    hint: EventHint | None = None,
    tracks: tuple[TrackEvidence, ...] | None = None,
    ball: tuple[BoxSample, ...] | None = None,
) -> FrameEvidence:
    return FrameEvidence(
        hint=hint or _hint(),
        frame_width=FRAME_W,
        frame_height=FRAME_H,
        tracks=tracks
        if tracks is not None
        else (_track(SHOOTER_ID, SHOOTER_BOX), _track(NEIGHBOUR_ID, NEIGHBOUR_BOX)),
        ball=ball if ball is not None else _ball_path(),
    )


# ------------------------------------------------------------------ event-time refinement


def test_refined_time_is_the_ball_release_onset() -> None:
    refinement = refine_event_time(_evidence())

    assert refinement.source == TIME_SOURCE_BALL_RELEASE
    assert refinement.refined_time_sec == pytest.approx(RELEASE_TIME)
    assert refinement.pass1_time_sec == EVENT_TIME
    assert refinement.shift_sec == pytest.approx(RELEASE_TIME - EVENT_TIME)
    assert refinement.window == DEFAULT_SEARCH_WINDOW


def test_role_window_finds_a_release_long_before_the_pass1_time() -> None:
    # Pass 1 timed the shot at the impact, 3 s after the release: outside +-2.5 s.
    early_release = EVENT_TIME - 3.0
    ball = _ball_path(early_release, start=EVENT_TIME - 4.0)

    symmetric = refine_event_time(_evidence(ball=ball))
    role = refine_event_time(_evidence(hint=_hint(window=SHOT_WINDOW), ball=ball))

    assert symmetric.source == TIME_SOURCE_PASS1
    assert role.source == TIME_SOURCE_BALL_RELEASE
    assert role.refined_time_sec == pytest.approx(early_release)
    assert role.window == SHOT_WINDOW


def test_role_window_does_not_search_past_its_end() -> None:
    late_release = EVENT_TIME + 2.0
    ball = _ball_path(late_release)

    symmetric = refine_event_time(_evidence(ball=ball))
    role = refine_event_time(_evidence(hint=_hint(window=SHOT_WINDOW), ball=ball))

    assert symmetric.source == TIME_SOURCE_BALL_RELEASE
    assert symmetric.refined_time_sec == pytest.approx(late_release)
    assert role.source == TIME_SOURCE_PASS1
    assert role.refined_time_sec == EVENT_TIME


def test_pass1_confidence_no_longer_narrows_the_search() -> None:
    late_release = EVENT_TIME + 2.0
    confident = refine_event_time(_evidence(ball=_ball_path(late_release)))
    unsure = refine_event_time(
        _evidence(hint=_hint(pass1_confidence=0.3), ball=_ball_path(late_release))
    )

    assert confident == unsure
    assert confident.source == TIME_SOURCE_BALL_RELEASE


def test_too_few_ball_samples_keep_the_pass1_time() -> None:
    ball = _ball_path()[_frame(RELEASE_TIME) - _frame(17.5) :][:2]

    refinement = refine_event_time(_evidence(ball=ball))

    assert refinement.source == TIME_SOURCE_PASS1
    assert refinement.refined_time_sec == EVENT_TIME


def test_events_without_ball_action_keep_the_pass1_time() -> None:
    refinement = refine_event_time(_evidence(hint=_hint(is_shot=False)))

    assert refinement.source == TIME_SOURCE_PASS1


def test_possession_events_are_refined() -> None:
    refinement = refine_event_time(_evidence(hint=_hint(is_shot=False, is_ball_action=True)))

    assert refinement.source == TIME_SOURCE_BALL_RELEASE


def test_ball_samples_across_a_gap_are_not_linked() -> None:
    before = _sample(19.0, _ball_box(HELD_BALL_X, HELD_BALL_Y))
    after = [_sample(t, _ball_box(300.0, HELD_BALL_Y)) for t in (20.0, 20.25, 20.5)]

    refinement = refine_event_time(_evidence(ball=(before, *after)))

    assert refinement.source == TIME_SOURCE_PASS1


def test_static_ball_keeps_the_pass1_time() -> None:
    ball = tuple(_sample(t, _ball_box(HELD_BALL_X, HELD_BALL_Y)) for t in _times(18.0, 22.0))

    refinement = refine_event_time(_evidence(ball=ball))

    assert refinement.source == TIME_SOURCE_PASS1


def _moving_ball(times: list[float], speed_px_per_sec: float) -> tuple[BoxSample, ...]:
    """Ball moving right at a constant speed from ``HELD_BALL_X`` at the first time."""
    start = times[0]
    return tuple(
        _sample(t, _ball_box(HELD_BALL_X + (t - start) * speed_px_per_sec, HELD_BALL_Y))
        for t in times
    )


def test_ball_already_moving_through_the_window_keeps_the_pass1_time() -> None:
    # 200 px/s on a 500 px diagonal is 0.4 diagonals/s: above release speed from the first
    # segment, but no speed increase is ever observed.
    ball = _moving_ball(_times(EVENT_TIME - 1.5, EVENT_TIME + 1.5), 200.0)

    refinement = refine_event_time(_evidence(ball=ball))

    assert refinement.source == TIME_SOURCE_PASS1
    assert refinement.refined_time_sec == EVENT_TIME


def test_first_segment_after_a_gap_is_never_an_onset() -> None:
    before = tuple(_sample(t, _ball_box(HELD_BALL_X, HELD_BALL_Y)) for t in (18.5, 18.75))
    after = _moving_ball(_times(20.0, 21.0), 200.0)

    refinement = refine_event_time(_evidence(ball=before + after))

    assert refinement.source == TIME_SOURCE_PASS1


def test_onset_is_measured_against_an_observed_segment_after_a_gap() -> None:
    # Gap 18.5 -> 19.75 s, then one observed still segment, then a release at 20.0 s.
    before = (_sample(18.5, _ball_box(HELD_BALL_X, HELD_BALL_Y)),)
    still = (_sample(19.75, _ball_box(HELD_BALL_X, HELD_BALL_Y)),)
    moving = _moving_ball(_times(20.0, 21.0), 200.0)

    refinement = refine_event_time(_evidence(ball=before + still + moving))

    assert refinement.source == TIME_SOURCE_BALL_RELEASE
    assert refinement.refined_time_sec == pytest.approx(20.0)


# ------------------------------------------------------------- multi-frame and ball carrier


def test_shot_prefers_the_ball_carrier_over_the_boxed_neighbour() -> None:
    refined = refine_match(_evidence())

    assert refined.track_id == SHOOTER_ID
    assert refined.carrier_decisive is True
    assert refined.ball_frames == 5


def test_non_shot_keeps_box_proximity_as_the_main_signal() -> None:
    refined = refine_match(_evidence(hint=_hint(is_shot=False, is_ball_action=True)))

    assert refined.track_id == NEIGHBOUR_ID


def test_without_ball_evidence_the_boxed_track_wins_and_nothing_is_decisive() -> None:
    refined = refine_match(_evidence(ball=()))

    assert refined.track_id == NEIGHBOUR_ID
    assert refined.carrier_decisive is False
    assert refined.ball_frames == 0


def test_opponent_ball_carrier_is_never_eligible() -> None:
    tracks = (
        _track(SHOOTER_ID, SHOOTER_BOX, TeamClass.OPPONENT),
        _track(NEIGHBOUR_ID, NEIGHBOUR_BOX),
    )

    refined = refine_match(_evidence(tracks=tracks))

    assert refined.track_id == NEIGHBOUR_ID
    assert [c.track_id for c in refined.candidates] == [NEIGHBOUR_ID]


def test_goalkeeper_event_needs_goalkeeper_evidence() -> None:
    tracks = (
        _track(SHOOTER_ID, SHOOTER_BOX),
        _track(NEIGHBOUR_ID, NEIGHBOUR_BOX, TeamClass.GOALKEEPER, goalkeeper=True),
    )

    refined = refine_match(_evidence(hint=_hint(is_goalkeeper_event=True), tracks=tracks))

    assert [c.track_id for c in refined.candidates] == [NEIGHBOUR_ID]


def test_identical_candidates_tie_on_the_lower_track_id() -> None:
    tracks = (_track(7, SHOOTER_BOX), _track(3, SHOOTER_BOX))

    refined = refine_match(
        _evidence(hint=_hint(target_bbox_normalized=None), tracks=tracks, ball=())
    )

    assert refined.track_id == 3
    assert refined.is_tied is True
    assert refined.margin == 0.0


def test_equally_close_carriers_vote_for_the_lower_track_id() -> None:
    tracks = (_track(7, SHOOTER_BOX), _track(3, SHOOTER_BOX))

    refined = refine_match(_evidence(tracks=tracks))

    assert refined.track_id == 3
    assert refined.is_tied is False


def test_track_without_observations_near_the_refined_time_is_no_candidate() -> None:
    far_only = TrackEvidence(9, (_sample(17.5, SHOOTER_BOX),), TeamClass.TRACKED, 1.0)

    refined = refine_match(_evidence(tracks=(far_only,), ball=()))

    assert refined.candidates == ()
    assert refined.best is None


def test_local_tracks_stay_candidates_next_to_a_far_one() -> None:
    far_only = TrackEvidence(9, (_sample(17.5, SHOOTER_BOX),), TeamClass.TRACKED, 1.0)
    local = _track(NEIGHBOUR_ID, NEIGHBOUR_BOX)

    refined = refine_match(_evidence(tracks=(far_only, local), ball=()))

    assert [c.track_id for c in refined.candidates] == [NEIGHBOUR_ID]


def test_refinement_is_deterministic() -> None:
    first = refine_match(_evidence()).to_dict()
    second = refine_match(_evidence()).to_dict()

    assert first == second


# ------------------------------------------------------------------- persistence round trip


def test_frame_evidence_round_trips_through_its_debug_dict() -> None:
    evidence = _evidence()

    restored = FrameEvidence.from_dict(evidence.to_dict())

    assert refine_match(restored).to_dict() == refine_match(evidence).to_dict()
    assert restored.to_dict() == evidence.to_dict()


def test_frame_evidence_keeps_full_precision_through_json() -> None:
    # 31.249 px over 0.25 s on a 500 px diagonal is just below release speed; rounding the
    # boxes to 2 digits would turn it into exactly 31.25 px and a release.
    times = (19.5, 19.75, 20.0, 20.25)
    xs = (HELD_BALL_X, HELD_BALL_X, HELD_BALL_X + 31.249, HELD_BALL_X + 62.498)
    ball = tuple(
        BoxSample(_frame(t), t + 1e-7, _ball_box(x, HELD_BALL_Y), 0.812345678)
        for t, x in zip(times, xs, strict=True)
    )
    tracks = (TrackEvidence(SHOOTER_ID, (_sample(20.0, SHOOTER_BOX),), TeamClass.TRACKED, 2 / 3),)
    evidence = _evidence(tracks=tracks, ball=ball)

    restored = FrameEvidence.from_dict(json.loads(json.dumps(evidence.to_dict())))

    # The written block always carries scene evidence; everything refinement reads is exact.
    assert replace(restored, scene=None) == evidence
    assert refine_event_time(restored) == refine_event_time(evidence)
    assert refine_event_time(evidence).source == TIME_SOURCE_PASS1


def test_unknown_schema_version_is_rejected() -> None:
    payload = _evidence().to_dict()
    payload["schemaVersion"] = FRAME_EVIDENCE_SCHEMA_VERSION + 1

    with pytest.raises(ValueError, match="schemaVersion"):
        FrameEvidence.from_dict(payload)


@pytest.mark.parametrize("field", ["eventTimeSec", "frameWidth", "pass1Confidence"])
def test_missing_required_field_is_rejected(field: str) -> None:
    payload = _evidence().to_dict()
    del payload[field]

    with pytest.raises(ValueError, match="malformed"):
        FrameEvidence.from_dict(payload)


def test_bad_box_is_rejected() -> None:
    payload = _evidence().to_dict()
    payload["ballCandidates"][0]["bbox"] = [1.0, 2.0]

    with pytest.raises(ValueError, match="bbox"):
        FrameEvidence.from_dict(payload)


# ------------------------------------------------------------------- ActorMatcher integration


def _observation(time_sec: float, box: tuple[float, float, float, float]) -> TrackletObservation:
    return TrackletObservation(_frame(time_sec), time_sec, box, 0.9, "White team")


def _live_tracklets() -> list[Tracklet]:
    times = _times(EVENT_TIME - 2.5, EVENT_TIME + 2.5)
    return [
        Tracklet(SHOOTER_ID, [_observation(t, SHOOTER_BOX) for t in times]),
        Tracklet(NEIGHBOUR_ID, [_observation(t, NEIGHBOUR_BOX) for t in times]),
    ]


def _live_ball() -> list[FrameDetection]:
    return [
        FrameDetection(s.frame_index, s.video_time_sec, s.bbox, 0.8, "ball", "ball")
        for s in _ball_path()
    ]


def _live_match(matcher: ActorMatcher, name: str = "Shot on Goal", **kwargs: object):
    context = make_context()
    candidate = make_candidate(context, name, bbox=list(NEIGHBOUR_HINT), time_sec=EVENT_TIME)
    return matcher.match_detailed(
        candidate,
        _live_tracklets(),
        context,
        FRAME_W,
        FRAME_H,
        ball_detections=_live_ball(),
        **kwargs,
    )


def test_refinement_flag_is_off_by_default() -> None:
    assert Settings(_env_file=None).pass2_refined_actor_matching is False


def test_flag_off_keeps_the_single_frame_pick_and_attaches_nothing() -> None:
    result = _live_match(ActorMatcher())

    assert result.matched is not None
    assert result.matched.tracklet.track_id == NEIGHBOUR_ID
    assert result.frame_evidence is None
    assert result.refined is None


def test_collecting_frame_evidence_never_changes_the_pick() -> None:
    plain = _live_match(ActorMatcher())
    collected = _live_match(ActorMatcher(), collect_frame_evidence=True)

    assert collected.matched == plain.matched
    assert collected.breakdowns == plain.breakdowns
    assert collected.refined is None
    assert collected.frame_evidence is not None
    assert len(collected.frame_evidence.tracks) == 2
    assert collected.frame_evidence.hint.is_shot is True


def test_flag_on_selects_the_refined_ball_carrier() -> None:
    result = _live_match(ActorMatcher(refinement_enabled=True))

    assert result.refined is not None
    assert result.matched is not None
    assert result.matched.tracklet.track_id == SHOOTER_ID
    assert result.matched.nearest_observation.video_time_sec == pytest.approx(RELEASE_TIME)
    assert result.failure_reason is None


def test_flag_on_keeps_the_single_frame_pick_when_refined_score_is_too_weak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_analyzer.pass2.actor_matcher.MIN_REFINED_SCORE", MIN_REFINED_SCORE + 10.0
    )

    result = _live_match(ActorMatcher(refinement_enabled=True))

    assert result.refined is not None
    assert result.matched is not None
    assert result.matched.tracklet.track_id == NEIGHBOUR_ID


def test_flag_on_keeps_the_single_frame_pick_when_no_track_is_near_the_refined_time() -> None:
    context = make_context()
    candidate = make_candidate(
        context, "Shot on Goal", bbox=list(NEIGHBOUR_HINT), time_sec=EVENT_TIME
    )
    tracklets = [Tracklet(NEIGHBOUR_ID, [_observation(17.5, NEIGHBOUR_BOX)])]

    def run(matcher: ActorMatcher):
        return matcher.match_detailed(
            candidate,
            tracklets,
            context,
            FRAME_W,
            FRAME_H,
            ball_detections=[],
            collect_frame_evidence=True,
        )

    base, refined = run(ActorMatcher()), run(ActorMatcher(refinement_enabled=True))

    assert refined.refined is not None
    assert refined.refined.candidates == ()
    assert refined.matched == base.matched
    assert refined.failure_reason == base.failure_reason


def test_flag_on_records_the_single_frame_pick_next_to_the_refined_one() -> None:
    result = _live_match(ActorMatcher(refinement_enabled=True))

    assert result.single_frame_track_id == NEIGHBOUR_ID
    assert result.matched is not None
    assert result.matched.tracklet.track_id == SHOOTER_ID


def test_ball_action_ids_are_profile_owned_and_exclude_goalkeeper_events() -> None:
    profile = WaterPoloProfile()

    assert profile.is_ball_action_event(wp.KEY_PASS) is True
    assert profile.is_ball_action_event(wp.SAVE) is False
    assert profile.ball_action_event_ids.isdisjoint(profile.strict_goalkeeper_event_ids)
