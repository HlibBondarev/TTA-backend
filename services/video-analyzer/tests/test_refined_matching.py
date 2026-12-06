"""Tests for #183 event-time refinement, multi-frame matching and ball-carrier evidence."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.config import Settings
from video_analyzer.pass2.actor_matcher import EXCLUDED_LOW_SPATIAL, ActorMatcher
from video_analyzer.pass2.refined_matching import (
    DEFAULT_SEARCH_WINDOW,
    FRAME_EVIDENCE_SCHEMA_VERSION,
    MAX_BALL_SPEED,
    MIN_REFINED_SCORE,
    TEAM_BONUS_FULL_EVIDENCE,
    TIME_SOURCE_BALL_RELEASE,
    TIME_SOURCE_PASS1,
    TRACKED_TEAM_BONUS,
    BoxSample,
    EventHint,
    FrameEvidence,
    RefinedCandidate,
    RefinedMatch,
    TimeRefinement,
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


# The 400 x 300 test frame has a 500 px diagonal, so 1 diagonal per second is 500 px/s.
DIAGONAL_PX = 500.0
RESTING_BALL = (205.0, HELD_BALL_Y)
"""A ball resting inside the neighbour's box."""
SPIKE_BALL = (395.0, 250.0)
"""A ball-like object far from every player."""


def _ball_at(positions: dict[float, tuple[float, float]]) -> tuple[BoxSample, ...]:
    return tuple(_sample(t, _ball_box(x, y)) for t, (x, y) in sorted(positions.items()))


def _rebound_ball() -> tuple[BoxSample, ...]:
    """Held by the shooter until 20.25 s, at rest by the neighbour from 20.5 s, then a spike.

    The real release starts at 20.25 s. The spike at 21.25 s is the largest speed increase of
    the window, but the ball cannot cover that distance in one sample.
    """
    positions = {t: (HELD_BALL_X, HELD_BALL_Y) for t in _times(19.0, 20.25)}
    positions.update({t: RESTING_BALL for t in (20.5, 20.75, 21.0)})
    positions[21.25] = SPIKE_BALL
    return _ball_at(positions)


def test_a_ball_jump_faster_than_any_flight_is_not_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ball = _rebound_ball()

    refinement = refine_event_time(_evidence(ball=ball))

    assert refinement.source == TIME_SOURCE_BALL_RELEASE
    assert refinement.refined_time_sec == pytest.approx(20.25)
    # Without the speed bound the spike is the largest speed increase and moves the release.
    monkeypatch.setattr("video_analyzer.pass2.refined_matching.MAX_BALL_SPEED", 100.0)
    assert refine_event_time(_evidence(ball=ball)).refined_time_sec == pytest.approx(21.0)


def test_the_shooter_stays_the_carrier_when_a_spike_would_move_the_release(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evidence = _evidence(ball=_rebound_ball())

    assert refine_match(evidence).track_id == SHOOTER_ID
    # A release moved onto the resting ball would hand the possession votes to the neighbour.
    monkeypatch.setattr("video_analyzer.pass2.refined_matching.MAX_BALL_SPEED", 100.0)
    assert refine_match(evidence).track_id == NEIGHBOUR_ID


def test_a_ball_jump_cuts_the_link_so_the_segment_after_it_is_never_an_onset() -> None:
    still = tuple(_sample(t, _ball_box(HELD_BALL_X, HELD_BALL_Y)) for t in _times(19.0, 19.75))
    # 19.75 -> 20.0 s jumps 210 px (1.7 diagonals/s); the flight after it has no observed
    # prior speed, so it cannot be an onset either.
    after = tuple(
        _sample(t, _ball_box(330.0 - (t - 20.0) * 200.0, HELD_BALL_Y)) for t in _times(20.0, 21.0)
    )

    refinement = refine_event_time(_evidence(ball=still + after))

    assert refinement.source == TIME_SOURCE_PASS1
    assert refinement.refined_time_sec == EVENT_TIME


@pytest.mark.parametrize(
    ("speed_px_per_sec", "source"),
    [
        (MAX_BALL_SPEED * DIAGONAL_PX, TIME_SOURCE_BALL_RELEASE),
        (MAX_BALL_SPEED * DIAGONAL_PX + 4.0, TIME_SOURCE_PASS1),
    ],
)
def test_ball_speed_bound_is_inclusive(speed_px_per_sec: float, source: str) -> None:
    still = tuple(_sample(t, _ball_box(HELD_BALL_X, HELD_BALL_Y)) for t in _times(19.0, 19.75))
    flight = _moving_ball(_times(20.0, 21.0), speed_px_per_sec)

    refinement = refine_event_time(_evidence(ball=still + flight))

    assert refinement.source == source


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
    tracks = (_track(7, NEIGHBOUR_BOX), _track(3, NEIGHBOUR_BOX))

    refined = refine_match(_evidence(tracks=tracks, ball=()))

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


# ------------------------------------------------------------------- evidence-based scoring

FAR_BOX = (350.0, 100.0, 390.0, 180.0)
"""150 px from the neighbour hint centre: no IoU and no proximity, so no spatial evidence."""
NEAR_BOX = (260.0, 100.0, 300.0, 180.0)
"""60 px from the hint centre without overlap: a weak but real spatial match (about 0.18)."""
WEAK_BOX = (305.0, 100.0, 345.0, 180.0)
"""105 px from the hint centre: spatial evidence below the full-team-bonus level."""
OVERLAP_BOX = (210.0, 100.0, 250.0, 180.0)
"""Overlaps the hint box: strong spatial evidence."""


def _unknown_team_track(track_id: int, box: tuple[float, float, float, float]) -> TrackEvidence:
    return _track(track_id, box, TeamClass.UNKNOWN)


def _scores_by_track(refined: RefinedMatch) -> dict[int, RefinedCandidate]:
    return {candidate.track_id: candidate for candidate in refined.candidates}


def test_team_bonus_alone_never_wins_a_track_without_spatial_or_carrier_evidence() -> None:
    tracks = (_track(1, FAR_BOX), _unknown_team_track(2, NEAR_BOX))

    refined = refine_match(_evidence(tracks=tracks, ball=()))

    by_track = _scores_by_track(refined)
    assert by_track[1].spatial == 0.0
    assert by_track[1].carrier == 0.0
    assert by_track[1].team_bonus == 0.0
    assert by_track[1].score == 0.0
    assert refined.track_id == 2
    assert refined.accepted is not None
    assert refined.accepted.track_id == 2


def test_a_field_without_any_evidence_abstains() -> None:
    tracks = (_track(1, FAR_BOX), _track(2, FAR_BOX))

    refined = refine_match(_evidence(tracks=tracks, ball=()))

    assert [candidate.score for candidate in refined.candidates] == [0.0, 0.0]
    assert refined.best is None
    assert refined.accepted is None
    assert refined.track_id is None
    assert refined.is_tied is False


def test_team_bonus_scales_with_the_evidence_behind_it() -> None:
    tracks = (_track(1, WEAK_BOX), _track(2, OVERLAP_BOX))

    by_track = _scores_by_track(refine_match(_evidence(tracks=tracks, ball=())))

    weak, strong = by_track[1], by_track[2]
    assert weak.spatial < TEAM_BONUS_FULL_EVIDENCE <= strong.spatial
    for candidate in (weak, strong):
        expected = TRACKED_TEAM_BONUS * min(1.0, candidate.spatial / TEAM_BONUS_FULL_EVIDENCE)
        assert candidate.team_bonus == pytest.approx(expected)
    assert strong.team_bonus == pytest.approx(TRACKED_TEAM_BONUS)
    assert 0.0 < weak.team_bonus < TRACKED_TEAM_BONUS


@pytest.mark.parametrize("is_shot", [True, False])
@pytest.mark.parametrize("far_ball", [False, True])
def test_without_a_ball_carrier_the_spatial_evidence_carries_the_whole_score(
    is_shot: bool, far_ball: bool
) -> None:
    # The carrier weight is dropped, not left unused: shot and non-shot scores are alike.
    ball = (
        tuple(_sample(t, _ball_box(380.0, 280.0)) for t in _times(18.0, 22.0)) if far_ball else ()
    )
    hint = _hint(is_shot=is_shot, is_ball_action=not is_shot)

    refined = refine_match(
        _evidence(hint=hint, tracks=(_unknown_team_track(2, NEAR_BOX),), ball=ball)
    )

    best = refined.best
    assert best is not None
    assert best.carrier == 0.0
    assert best.score == pytest.approx(best.spatial)
    assert (refined.ball_frames > 0) is far_ball


def test_low_spatial_score_is_a_soft_term_for_a_ball_carrier() -> None:
    refined = refine_match(_evidence())

    by_track = _scores_by_track(refined)
    assert by_track[SHOOTER_ID].spatial < by_track[NEIGHBOUR_ID].spatial
    assert by_track[SHOOTER_ID].spatial < 0.15
    assert refined.track_id == SHOOTER_ID


def _partial_shooter_track() -> TrackEvidence:
    """The shooter is seen only until the release; the neighbour is seen the whole window."""
    samples = tuple(_sample(t, SHOOTER_BOX) for t in _times(19.0, RELEASE_TIME))
    return TrackEvidence(SHOOTER_ID, samples, TeamClass.TRACKED, 1.0)


def test_hintless_event_ranks_by_carrier_evidence_not_by_coverage() -> None:
    tracks = (_partial_shooter_track(), _track(NEIGHBOUR_ID, NEIGHBOUR_BOX))

    refined = refine_match(_evidence(hint=_hint(target_bbox_normalized=None), tracks=tracks))

    by_track = _scores_by_track(refined)
    shooter = by_track[SHOOTER_ID]
    assert by_track[NEIGHBOUR_ID].coverage > shooter.coverage
    assert by_track[NEIGHBOUR_ID].score == 0.0
    assert refined.track_id == SHOOTER_ID
    assert refined.carrier_decisive is True
    # Only the carrier channel exists, so it carries the whole score (no unused spatial weight).
    assert shooter.score == pytest.approx(shooter.carrier + shooter.team_bonus)


def test_hintless_event_without_a_ball_carrier_abstains_instead_of_ranking_by_coverage() -> None:
    tracks = (_track(7, NEIGHBOUR_BOX), _track(3, SHOOTER_BOX))

    refined = refine_match(
        _evidence(hint=_hint(target_bbox_normalized=None), tracks=tracks, ball=())
    )

    assert all(candidate.coverage == 1.0 for candidate in refined.candidates)
    assert refined.best is None
    assert refined.accepted is None


def _match_of(*scores: float) -> RefinedMatch:
    candidates = tuple(
        RefinedCandidate(index + 1, 0.0, 0.0, 0.0, 0.0, 0.0, score)
        for index, score in enumerate(scores)
    )
    return RefinedMatch(TimeRefinement.at_pass1(_hint()), candidates)


def test_accepted_pick_needs_the_minimum_score_inclusively() -> None:
    at_minimum = _match_of(MIN_REFINED_SCORE, 0.0)
    below_minimum = _match_of(MIN_REFINED_SCORE - 0.0001, 0.0)

    assert at_minimum.accepted is not None
    assert at_minimum.accepted.track_id == 1
    assert below_minimum.best is not None
    assert below_minimum.accepted is None


def test_a_zero_score_is_never_a_pick() -> None:
    match = _match_of(0.0, 0.0)

    assert match.best is None
    assert match.accepted is None
    assert match.track_id is None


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


def test_refinement_flag_is_on_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PASS2_REFINED_ACTOR_MATCHING", raising=False)

    assert Settings(_env_file=None).pass2_refined_actor_matching is True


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
        "video_analyzer.pass2.refined_matching.MIN_REFINED_SCORE", MIN_REFINED_SCORE + 10.0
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


def test_low_spatial_ball_carrier_is_gated_out_of_the_single_frame_pick_only() -> None:
    result = _live_match(ActorMatcher(refinement_enabled=True))

    shooter = next(b for b in result.breakdowns if b.track_id == SHOOTER_ID)
    assert shooter.exclusion_reason == EXCLUDED_LOW_SPATIAL
    assert result.single_frame_track_id == NEIGHBOUR_ID
    assert result.matched is not None
    assert result.matched.tracklet.track_id == SHOOTER_ID


def test_low_spatial_ball_carrier_keeps_its_measured_ball_proximity() -> None:
    result = _live_match(ActorMatcher(refinement_enabled=True))

    shooter = next(b for b in result.breakdowns if b.track_id == SHOOTER_ID)
    evidence = result.ball_evidence()
    assert shooter.exclusion_reason == EXCLUDED_LOW_SPATIAL
    assert shooter.ball_bonus > 0.0
    assert evidence is not None
    assert evidence.ball_bonus == shooter.ball_bonus


def test_flag_on_keeps_the_single_frame_pick_of_a_hintless_event_without_ball_evidence() -> None:
    context = make_context()
    candidate = replace(
        make_candidate(context, "Steal", time_sec=EVENT_TIME), actor_bbox_normalized=None
    )

    def run(matcher: ActorMatcher):
        return matcher.match_detailed(
            candidate,
            _live_tracklets(),
            context,
            FRAME_W,
            FRAME_H,
            ball_detections=[],
            collect_frame_evidence=True,
        )

    base, refined = run(ActorMatcher()), run(ActorMatcher(refinement_enabled=True))

    assert refined.refined is not None
    assert refined.refined.best is None
    assert refined.matched is not None
    assert refined.matched == base.matched


def test_live_refined_pick_is_what_the_replay_of_its_persisted_evidence_decides() -> None:
    live = _live_match(ActorMatcher(refinement_enabled=True))
    assert live.frame_evidence is not None
    assert live.matched is not None

    persisted = FrameEvidence.from_dict(json.loads(json.dumps(live.frame_evidence.to_dict())))
    replayed = refine_match(persisted)

    assert replayed.accepted is not None
    assert replayed.accepted.track_id == live.matched.tracklet.track_id
    assert replayed.to_dict() == live.refined.to_dict()


def test_live_and_replay_both_keep_the_single_frame_pick_below_the_minimum_score(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "video_analyzer.pass2.refined_matching.MIN_REFINED_SCORE", MIN_REFINED_SCORE + 10.0
    )
    live = _live_match(ActorMatcher(refinement_enabled=True))
    assert live.frame_evidence is not None
    assert live.matched is not None

    replayed = refine_match(FrameEvidence.from_dict(live.frame_evidence.to_dict()))

    assert live.matched.tracklet.track_id == live.single_frame_track_id == NEIGHBOUR_ID
    assert replayed.accepted is None


def test_ball_action_ids_are_profile_owned_and_exclude_goalkeeper_events() -> None:
    profile = WaterPoloProfile()

    assert profile.is_ball_action_event(wp.KEY_PASS) is True
    assert profile.is_ball_action_event(wp.SAVE) is False
    assert profile.ball_action_event_ids.isdisjoint(profile.strict_goalkeeper_event_ids)
