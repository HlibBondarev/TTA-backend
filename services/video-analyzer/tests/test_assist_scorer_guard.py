"""``ASSIST_SAME_AS_SCORER`` (#207): an assist never resolves to the scorer of its goal."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass1.goal_linker import goal_of_cause
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.actor_matcher import (
    ActorMatchResult,
    CandidateBreakdown,
    MatchedTracklet,
)
from video_analyzer.pass2.assist_scorer_guard import (
    ActorIdentity,
    RankedActor,
    SamePlayerBasis,
    box_agreement,
    carrier_identity,
    confident_cap,
    decide_assist,
    live_identity,
    ranked_actors,
    runner_up,
    same_player,
    scorer_distinct_pairs,
    scorer_identity,
)
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.refined_matching import (
    BoxSample,
    EventHint,
    FrameEvidence,
    RefinedCandidate,
    RefinedMatch,
    TimeRefinement,
    TrackEvidence,
    refine_match,
)
from video_analyzer.pass2.team_classifier import TeamClass, TeamEvidence
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.sport.profile import (
    DEFAULT_PASS2_GUARDRAIL_SPEC,
    Pass2Window,
    WaterPoloProfile,
)

PROFILE = WaterPoloProfile()
SPEC = DEFAULT_PASS2_GUARDRAIL_SPEC
STEP_SEC = 0.25
SCORER_BOX = (100.0, 100.0, 140.0, 180.0)
PASSER_BOX = (300.0, 100.0, 340.0, 180.0)
OTHER_BOX = (500.0, 100.0, 540.0, 180.0)
SHARED_TIMES = tuple(10.0 + index * STEP_SEC for index in range(6))
MIN_CONFIDENCE = 0.8
GOAL_INDEX = 9


def _boxes(box, times=SHARED_TIMES):
    return tuple((time_sec, box) for time_sec in times)


def _identity(track_id, box, cap=None, times=SHARED_TIMES) -> ActorIdentity:
    return ActorIdentity(track_id, _boxes(box, times), cap)


def _ranked(*actors: tuple[int, float, TeamClass]) -> tuple[RankedActor, ...]:
    return tuple(RankedActor(track_id, score, team) for track_id, score, team in actors)


# ------------------------------------------------------------------ same player


def test_same_cap_is_the_same_player() -> None:
    check = same_player(_identity(1, SCORER_BOX, 14), _identity(7, OTHER_BOX, 14), SPEC)

    assert check.basis == SamePlayerBasis.CAP
    assert check.same


def test_different_caps_are_different_players_even_on_the_same_box() -> None:
    check = same_player(_identity(1, SCORER_BOX, 4), _identity(7, SCORER_BOX, 14), SPEC)

    assert check.basis == SamePlayerBasis.CAP
    assert not check.same


def test_same_box_on_shared_frames_is_the_same_player_without_caps() -> None:
    check = same_player(_identity(11, SCORER_BOX), _identity(2, SCORER_BOX), SPEC)

    assert check.basis == SamePlayerBasis.BOX
    assert check.same
    assert check.shared_frames == len(SHARED_TIMES)
    assert check.matching_frames == len(SHARED_TIMES)


def test_one_unresolved_cap_falls_back_to_the_boxes() -> None:
    check = same_player(_identity(11, SCORER_BOX, 14), _identity(2, SCORER_BOX), SPEC)

    assert check.basis == SamePlayerBasis.BOX
    assert check.same


def test_distinct_boxes_on_shared_frames_are_different_players() -> None:
    check = same_player(_identity(11, PASSER_BOX), _identity(2, SCORER_BOX), SPEC)

    assert check.basis == SamePlayerBasis.BOX
    assert not check.same
    assert check.matching_frames == 0


def test_too_few_shared_frames_give_no_evidence() -> None:
    few = SHARED_TIMES[: SPEC.same_box_min_shared_frames - 1]

    check = same_player(_identity(11, SCORER_BOX, times=few), _identity(2, SCORER_BOX), SPEC)

    assert check.basis == SamePlayerBasis.NO_EVIDENCE
    assert not check.same


def test_a_pick_without_boxes_gives_no_evidence() -> None:
    check = same_player(ActorIdentity(None), _identity(2, SCORER_BOX), SPEC)

    assert check.basis == SamePlayerBasis.NO_EVIDENCE
    assert not check.same


def test_box_agreement_needs_a_majority_of_matching_frames() -> None:
    half = len(SHARED_TIMES) // 2
    mixed = _boxes(SCORER_BOX, SHARED_TIMES[:half]) + _boxes(OTHER_BOX, SHARED_TIMES[half:])

    shared, matching = box_agreement(mixed, _boxes(SCORER_BOX), SPEC)

    assert (shared, matching) == (len(SHARED_TIMES), half)
    assert same_player(ActorIdentity(1, mixed), _identity(2, SCORER_BOX), SPEC).same


def test_box_agreement_ignores_frames_outside_the_time_tolerance() -> None:
    shifted = tuple((time_sec + 0.1, box) for time_sec, box in _boxes(SCORER_BOX))

    assert box_agreement(shifted, _boxes(SCORER_BOX), SPEC) == (0, 0)


# ------------------------------------------------------------------ runner-up


def test_runner_up_is_the_best_other_tracked_tracklet() -> None:
    ranked = _ranked(
        (11, 0.9, TeamClass.TRACKED),
        (3, 0.8, TeamClass.OPPONENT),
        (4, 0.5, TeamClass.UNKNOWN),
        (1, 0.6, TeamClass.TRACKED),
        (5, 0.4, TeamClass.GOALKEEPER),
    )
    boxes = {1: _boxes(PASSER_BOX), 5: _boxes(OTHER_BOX)}

    fallback = runner_up(ranked, 11, _identity(2, SCORER_BOX), boxes, SPEC)

    assert fallback == RankedActor(1, 0.6, TeamClass.TRACKED)


def test_runner_up_tie_goes_to_the_lower_track_id() -> None:
    ranked = _ranked((11, 0.9, TeamClass.TRACKED), (8, 0.5, TeamClass.TRACKED))
    ranked += _ranked((6, 0.5, TeamClass.TRACKED))

    fallback = runner_up(ranked, 11, _identity(2, SCORER_BOX), {}, SPEC)

    assert fallback is not None
    assert fallback.track_id == 6


def test_runner_up_never_picks_another_fragment_of_the_scorer() -> None:
    ranked = _ranked((11, 0.9, TeamClass.TRACKED), (12, 0.8, TeamClass.TRACKED))
    ranked += _ranked((1, 0.3, TeamClass.TRACKED))
    boxes = {12: _boxes(SCORER_BOX), 1: _boxes(PASSER_BOX)}

    fallback = runner_up(ranked, 11, _identity(2, SCORER_BOX), boxes, SPEC)

    assert fallback is not None
    assert fallback.track_id == 1


def test_runner_up_is_none_without_an_eligible_tracklet() -> None:
    ranked = _ranked((11, 0.9, TeamClass.TRACKED), (3, 0.8, TeamClass.OPPONENT))

    assert runner_up(ranked, 11, _identity(2, SCORER_BOX), {}, SPEC) is None


# ------------------------------------------------------------------ decision


def test_assist_on_the_scorer_falls_back_to_the_runner_up() -> None:
    ranked = _ranked((11, 0.83, TeamClass.TRACKED), (1, 0.70, TeamClass.TRACKED))

    decision = decide_assist(
        _identity(11, SCORER_BOX),
        _identity(2, SCORER_BOX, cap=14),
        ranked,
        {1: _boxes(PASSER_BOX)},
        GOAL_INDEX,
        SPEC,
    )

    assert decision.flagged
    assert decision.final_track_id == 1
    assert decision.scorer_caps == frozenset({14})
    payload = decision.to_debug_dict()
    assert payload["samePlayer"] is True
    assert payload["fallbackTrackId"] == 1
    assert payload["goalEventIndex"] == GOAL_INDEX


def test_assist_on_another_player_keeps_its_pick() -> None:
    decision = decide_assist(
        _identity(1, PASSER_BOX), _identity(2, SCORER_BOX), (), {}, GOAL_INDEX, SPEC
    )

    assert not decision.flagged
    assert decision.final_track_id == 1
    assert decision.to_debug_dict()["fallbackTrackId"] is None


def test_assist_with_the_scorer_cap_drops_both_readings() -> None:
    decision = decide_assist(
        _identity(11, SCORER_BOX, cap=14),
        _identity(2, OTHER_BOX, cap=14),
        (),
        {},
        GOAL_INDEX,
        SPEC,
    )

    assert decision.flagged
    assert decision.check.basis == SamePlayerBasis.CAP
    assert decision.final_track_id is None
    assert decision.scorer_caps == frozenset({14})


# ------------------------------------------------------------------ goal links


def _event(name: str, time_sec: float, period: int = 1, positive: bool = True):
    candidate = make_candidate(make_context(), name, positive, time_sec=time_sec)
    candidate.period_number = period
    return candidate


def _events() -> list[Pass1EventCandidate]:
    return [
        _event("Assist", 10.0),
        _event("Goal", 12.0),
        _event("Steal", 20.0),
        _event("Goal", 25.0),
        _event("Assist", 30.0),
        _event("Goal", 31.0, period=2),
    ]


def test_goal_of_cause_is_the_next_goal_of_the_same_period() -> None:
    events = _events()

    assert goal_of_cause(events, 0, PROFILE.goal_event_ids) == 1
    assert goal_of_cause(events, 2, PROFILE.goal_event_ids) == 3
    assert goal_of_cause(events, 4, PROFILE.goal_event_ids) is None


def test_scorer_distinct_pairs_keep_linked_assists_only() -> None:
    pairs = scorer_distinct_pairs(_events(), [0, 2, 4], PROFILE)

    assert pairs == [(0, 1)]


# ------------------------------------------------------------------ live adapters


def _tracklet(track_id: int, box) -> Tracklet:
    observations = [
        TrackletObservation(round(t / STEP_SEC), t, box, 0.9, "player") for t in SHARED_TIMES
    ]
    return Tracklet(track_id, observations)


def _matched(tracklet: Tracklet) -> MatchedTracklet:
    return MatchedTracklet(tracklet, 0.8, tracklet.observations[0])


def _breakdown(track_id: int, score: float | None, team: TeamClass) -> CandidateBreakdown:
    return CandidateBreakdown(track_id, TeamEvidence(team_class=team), final_score=score)


def _evidence(*tracks: TrackEvidence) -> FrameEvidence:
    hint = EventHint(12.0, 0.9, None, True, True, False, Pass2Window(4.0, 1.5))
    return FrameEvidence(hint, 640, 480, tracks)


def _track_evidence(track_id: int, box, team=TeamClass.TRACKED) -> TrackEvidence:
    samples = tuple(BoxSample(round(t / STEP_SEC), t, box, 0.9) for t in SHARED_TIMES)
    return TrackEvidence(track_id, samples, team, tracked_share=1.0)


def _refined(*candidates: tuple[int, float]) -> RefinedMatch:
    time = TimeRefinement(12.0, 11.0, "BALL_RELEASE", Pass2Window(4.0, 1.5))
    return RefinedMatch(
        time, tuple(RefinedCandidate(tid, 0.0, 1.0, 1.0, 1.0, 0.1, s) for tid, s in candidates)
    )


@pytest.mark.parametrize(("confidence", "expected"), [(0.9, 14), (0.8, 14), (0.5, None)])
def test_confident_cap_needs_the_minimum_confidence(confidence: float, expected) -> None:
    cap = CapResolutionResult(resolved_cap_number=14, confidence=confidence)

    assert confident_cap(cap, MIN_CONFIDENCE) == expected


def test_confident_cap_of_a_missing_reading_is_none() -> None:
    assert confident_cap(None, MIN_CONFIDENCE) is None


def test_live_identity_uses_the_final_pick_and_its_boxes() -> None:
    result = ActorMatchResult(matched=_matched(_tracklet(3, SCORER_BOX)))
    cap = CapResolutionResult(resolved_cap_number=7, confidence=0.95)

    identity = live_identity(result, cap, MIN_CONFIDENCE)

    assert identity.track_id == 3
    assert identity.cap_number == 7
    assert identity.boxes == _boxes(SCORER_BOX)


def test_live_identity_without_a_pick_has_no_boxes() -> None:
    identity = live_identity(ActorMatchResult(matched=None), None, MIN_CONFIDENCE)

    assert identity == ActorIdentity(None)


def test_ranked_actors_follow_the_single_frame_scores() -> None:
    result = ActorMatchResult(
        matched=None,
        breakdowns=[
            _breakdown(1, 0.6, TeamClass.TRACKED),
            _breakdown(2, None, TeamClass.OPPONENT),
            _breakdown(3, 0.4, TeamClass.UNKNOWN),
        ],
    )

    assert ranked_actors(result) == _ranked(
        (1, 0.6, TeamClass.TRACKED), (3, 0.4, TeamClass.UNKNOWN)
    )
    assert ranked_actors(None) == ()


def test_ranked_actors_follow_the_refined_scores_when_they_replaced_the_pick() -> None:
    evidence = _evidence(_track_evidence(1, PASSER_BOX), _track_evidence(2, SCORER_BOX))
    result = ActorMatchResult(
        matched=None,
        breakdowns=[_breakdown(9, 0.9, TeamClass.TRACKED)],
        frame_evidence=evidence,
        refined=_refined((1, 0.7), (2, 0.3)),
    )

    assert ranked_actors(result) == _ranked(
        (1, 0.7, TeamClass.TRACKED), (2, 0.3, TeamClass.TRACKED)
    )


def test_scorer_identity_keeps_the_goal_pick() -> None:
    result = ActorMatchResult(matched=_matched(_tracklet(4, OTHER_BOX)))

    assert scorer_identity(result, None, MIN_CONFIDENCE).track_id == 4


def test_scorer_identity_without_evidence_stays_unknown() -> None:
    identity = scorer_identity(ActorMatchResult(matched=None), None, MIN_CONFIDENCE)

    assert identity.track_id is None


def test_carrier_identity_is_none_without_a_refined_pick() -> None:
    evidence = _evidence(_track_evidence(2, SCORER_BOX))

    assert carrier_identity(evidence, None) is None


def test_scorer_identity_falls_back_to_the_ball_carrier() -> None:
    carrier = _track_evidence(2, SCORER_BOX)
    balls = tuple(
        BoxSample(round(t / STEP_SEC), t, (110.0, 110.0, 118.0, 118.0), 0.9) for t in SHARED_TIMES
    )
    evidence = replace(_evidence(carrier, _track_evidence(5, OTHER_BOX)), ball=balls)
    result = ActorMatchResult(matched=None, frame_evidence=evidence)

    identity = scorer_identity(result, None, MIN_CONFIDENCE)

    assert identity.track_id == 2
    assert identity.boxes == _boxes(SCORER_BOX)


def test_carrier_identity_ignores_a_refined_pick_without_ball_evidence() -> None:
    target = (100 / 640, 100 / 480, 140 / 640, 180 / 480)
    hint = EventHint(12.0, 0.9, target, True, False, False, Pass2Window(4.0, 1.5))
    tracks = (_track_evidence(2, SCORER_BOX), _track_evidence(5, OTHER_BOX))
    evidence = FrameEvidence(hint, 640, 480, tracks)

    assert refine_match(evidence).accepted is not None
    assert carrier_identity(evidence, None) is None
