"""Auto-confirm gates of #179 and #235: shot, conflict, goal side, non-possession and margin."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.support import CODE_STEAL, make_candidate, make_context
from tests.test_actor_matcher_team_ball import _match, _tracklet
from tests.test_orchestrator_and_api import (
    _orchestrator_with,
)
from video_analyzer.config import Settings
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.gemini_client import BasePass1Analyzer
from video_analyzer.pass1.models import (
    UNVERIFIED_REASON,
    Pass1ChunkResult,
    Pass1EventCandidate,
    Pass1RawEvent,
)
from video_analyzer.pass2.auto_confirm_gates import (
    CONFLICT_WINDOW_SEC,
    SIMULATED_MIN_ACTOR_MARGIN,
    conflicting_event_indices,
    goal_side_inconsistent,
    low_actor_margin,
    non_possession_actor_ambiguous,
    runner_up_margin,
    verified_conflict_indices,
)
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.failure_reasons import (
    REVIEW_BALL_EVIDENCE_MISSING,
    REVIEW_CONFLICTING_EVENT_NEARBY,
    REVIEW_GOAL_SIDE_INCONSISTENT,
    REVIEW_LOW_ACTOR_MARGIN,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
    REVIEW_SHOT_ACTOR_AMBIGUOUS,
    REVIEW_WEAK_ACTOR_MATCH,
)
from video_analyzer.pass2.lineup_matcher import (
    ActorEvidence,
    GateSignals,
    LineupMatcher,
    evaluate_gates,
)
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport.profile import DefaultProfile, WaterPoloProfile
from video_analyzer.sport.water_polo_ids import SAVE, SHOT_ON_GOAL, STEAL

GOOD_SCORE = 0.6
MIN_CAP_CONFIDENCE = 0.6
PROFILE = WaterPoloProfile()
NEW_GATES = (
    REVIEW_SHOT_ACTOR_AMBIGUOUS,
    REVIEW_CONFLICTING_EVENT_NEARBY,
    REVIEW_GOAL_SIDE_INCONSISTENT,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
)


def _candidate(name: str = "Steal", is_positive: bool = True, **kwargs) -> Pass1EventCandidate:
    return make_candidate(make_context(), name, is_positive, **kwargs)


def _resolve(
    candidate: Pass1EventCandidate,
    evidence: ActorEvidence | None = None,
    *,
    matcher: LineupMatcher | None = None,
    conflicting_event_nearby: bool = False,
    number: int = 7,
):
    cap_result = CapResolutionResult(
        resolved_cap_number=number, confidence=0.95, candidate_scores={number: 0.95}
    )
    return (matcher or LineupMatcher()).resolve(
        candidate,
        cap_result,
        make_context(),
        MIN_CAP_CONFIDENCE,
        actor_evidence=evidence or ActorEvidence(GOOD_SCORE, TeamClass.TRACKED),
        conflicting_event_nearby=conflicting_event_nearby,
    )


# ------------------------------------------------------------------ conflict detection


def test_conflict_marks_both_events_of_a_close_pair_in_any_input_order() -> None:
    assert conflicting_event_indices([1587.5, 300.0, 1587.0]) == frozenset({0, 2})


def test_conflict_window_is_inclusive_at_one_second() -> None:
    assert conflicting_event_indices([10.0, 10.0 + CONFLICT_WINDOW_SEC]) == frozenset({0, 1})


def test_events_just_outside_the_window_do_not_conflict() -> None:
    assert conflicting_event_indices([10.0, 11.01]) == frozenset()


def test_float_subtraction_overshoots_one_second_for_these_timestamps() -> None:
    assert 8.3 - 7.3 > CONFLICT_WINDOW_SEC  # 1.0000000000000009: absorbed by the tolerance


@pytest.mark.parametrize("pair", [(7.3, 8.3), (9.3, 10.3), (0.1, 1.1)])
def test_exact_one_second_gap_survives_floating_point_error(pair: tuple[float, float]) -> None:
    assert conflicting_event_indices(list(pair)) == frozenset({0, 1})


def test_a_one_millisecond_longer_gap_is_outside_the_window() -> None:
    assert conflicting_event_indices([10.0, 11.001]) == frozenset()


def test_a_sub_millisecond_excess_over_the_window_is_outside() -> None:
    assert conflicting_event_indices([10.0, 11.0004]) == frozenset()


def _timed(time_sec: float, *reasons: str) -> Pass1EventCandidate:
    candidate = _candidate("Steal", time_sec=time_sec)
    candidate.review_reasons.extend(reasons)
    return candidate


def test_unverified_events_neither_conflict_nor_cause_a_conflict() -> None:
    events = [_timed(10.0), _timed(10.5, UNVERIFIED_REASON), _timed(30.0)]

    assert verified_conflict_indices(events) == frozenset()


def test_verified_conflicts_map_back_to_the_original_indices() -> None:
    events = [_timed(5.0, UNVERIFIED_REASON), _timed(10.0), _timed(10.4, UNVERIFIED_REASON)]
    events.append(_timed(10.8))

    assert verified_conflict_indices(events) == frozenset({1, 3})


def test_other_review_reasons_do_not_exclude_an_event_from_conflicts() -> None:
    events = [_timed(10.0, "LOW_EVENT_CONFIDENCE"), _timed(10.5)]

    assert verified_conflict_indices(events) == frozenset({0, 1})


def test_identical_times_conflict() -> None:
    assert conflicting_event_indices([745.0, 745.0]) == frozenset({0, 1})


def test_a_chain_of_close_events_marks_every_member() -> None:
    assert conflicting_event_indices([0.0, 0.8, 1.6, 5.0]) == frozenset({0, 1, 2})


@pytest.mark.parametrize("times", [[], [42.0]])
def test_no_conflict_without_a_neighbour(times: list[float]) -> None:
    assert conflicting_event_indices(times) == frozenset()


# ------------------------------------------------------------------ runner-up margin


def test_runner_up_margin_is_the_gap_between_the_two_best_scores() -> None:
    assert runner_up_margin([0.3557, 0.3745, 0.3153]) == pytest.approx(0.0188)


def test_runner_up_margin_is_none_without_a_runner_up() -> None:
    assert runner_up_margin([0.3658]) is None


def test_tied_scores_have_a_zero_margin() -> None:
    assert runner_up_margin([0.5, 0.5]) == 0.0


@pytest.mark.parametrize(
    ("margin", "threshold", "expected"),
    [
        (0.0188, None, False),
        (0.0188, SIMULATED_MIN_ACTOR_MARGIN, True),
        (SIMULATED_MIN_ACTOR_MARGIN, SIMULATED_MIN_ACTOR_MARGIN, False),
        (0.1187, SIMULATED_MIN_ACTOR_MARGIN, False),
        (None, SIMULATED_MIN_ACTOR_MARGIN, False),
    ],
)
def test_low_actor_margin(margin: float | None, threshold: float | None, expected: bool) -> None:
    assert low_actor_margin(margin, threshold) is expected


# ------------------------------------------------------------------ goal side


def _oriented(name: str, zone: str | None, defended: str | None, is_positive: bool = True):
    candidate = _candidate(name, is_positive, pool_zone_hint=zone)
    candidate.orientation_defended_side = defended  # type: ignore[assignment]
    return candidate


def test_shot_at_the_attacked_goal_is_consistent() -> None:
    assert goal_side_inconsistent(_oriented("Shot on Goal", "right_goal", "left"), PROFILE) is False


def test_goal_at_the_defended_goal_is_inconsistent() -> None:
    assert goal_side_inconsistent(_oriented("Goal", "left_goal", "left"), PROFILE) is True


def test_side_gate_ignores_the_per_chunk_direction_when_unresolved() -> None:
    candidate = _oriented("Goal", "left_goal", None)
    candidate.tracked_attack_direction = "right"  # per-chunk: the goal is at the defended goal

    assert goal_side_inconsistent(candidate, PROFILE) is False


@pytest.mark.parametrize("zone", ["opponent_goal_area", "center", None])
def test_relative_or_missing_zone_never_blocks(zone: str | None) -> None:
    assert goal_side_inconsistent(_oriented("Goal", zone, "left"), PROFILE) is False


def test_event_without_a_side_rule_never_blocks() -> None:
    assert goal_side_inconsistent(_oriented("Steal", "left_goal", "left"), PROFILE) is False


def test_goalkeeper_event_is_left_to_the_goalkeeper_side_gate() -> None:
    save = _oriented("Save", "right_goal", "left")

    assert goal_side_inconsistent(save, PROFILE) is False


def test_neutral_profile_has_no_side_rules() -> None:
    assert goal_side_inconsistent(_oriented("Goal", "left_goal", "left"), DefaultProfile()) is False


# ------------------------------------------------------------------ lineup matcher gates


@pytest.mark.parametrize(
    ("name", "is_positive"), [("Shot on Goal", True), ("Goal", True), ("Shot Blocked", False)]
)
def test_shot_class_event_is_never_auto_confirmed(name: str, is_positive: bool) -> None:
    outcome = _resolve(_candidate(name, is_positive))

    assert outcome.match_lineup_id is None
    assert outcome.needs_review is True
    assert outcome.review_reasons == [REVIEW_SHOT_ACTOR_AMBIGUOUS]
    assert outcome.gate_outcomes[REVIEW_SHOT_ACTOR_AMBIGUOUS] is True


@pytest.mark.parametrize("has_ball_evidence", [False, True, None])
def test_blocked_shot_is_gated_as_a_shot_although_it_is_not_seeded_as_one(
    has_ball_evidence: bool | None,
) -> None:
    candidate = _candidate("Shot Blocked", False)
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, has_ball_evidence=has_ball_evidence)

    outcome = _resolve(candidate, evidence)

    assert candidate.definition.is_shot is False
    assert outcome.match_lineup_id is None
    assert outcome.review_reasons == [REVIEW_SHOT_ACTOR_AMBIGUOUS]
    assert outcome.gate_outcomes[REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS] is False
    # Not a ball action either: the ball-evidence gate stays out of it.
    assert REVIEW_BALL_EVIDENCE_MISSING not in outcome.gate_outcomes


def test_neutral_profile_has_no_shot_actions() -> None:
    outcomes = evaluate_gates(_candidate("Shot Blocked", False), DefaultProfile(), None)

    assert outcomes[REVIEW_SHOT_ACTOR_AMBIGUOUS] is False


def test_shot_gate_keeps_the_ranked_candidates() -> None:
    outcome = _resolve(_candidate("Shot on Goal"))

    assert [c.cap_number for c in outcome.candidate_lineup_ids] == [7]
    assert outcome.cap_confidence == 0.95


def test_non_shot_event_with_a_strong_actor_still_auto_confirms() -> None:
    outcome = _resolve(_candidate("Steal"))

    assert outcome.match_lineup_id is not None
    assert outcome.needs_review is False
    assert all(outcome.gate_outcomes[gate] is False for gate in NEW_GATES)


def test_conflicting_event_nearby_blocks_auto_confirm() -> None:
    outcome = _resolve(_candidate("Steal"), conflicting_event_nearby=True)

    assert outcome.match_lineup_id is None
    assert outcome.review_reasons == [REVIEW_CONFLICTING_EVENT_NEARBY]


def test_goal_side_gate_runs_without_actor_evidence() -> None:
    # Every field event with a water polo side rule is a shot or a non-possession event, so on real
    # data another gate already blocks it; the side gate is still evaluated and reported on its own.
    candidate = _oriented("Goal", "left_goal", "left")

    outcomes = evaluate_gates(candidate, PROFILE, None)

    assert outcomes[REVIEW_GOAL_SIDE_INCONSISTENT] is True
    assert outcomes[REVIEW_SHOT_ACTOR_AMBIGUOUS] is True


def test_goal_side_inconsistent_reason_is_reported_by_the_matcher() -> None:
    outcome = _resolve(_oriented("Goal", "left_goal", "left"))

    assert outcome.review_reasons == [REVIEW_SHOT_ACTOR_AMBIGUOUS, REVIEW_GOAL_SIDE_INCONSISTENT]


def test_margin_gate_is_off_by_default() -> None:
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, runner_up_margin=0.0188)

    outcome = _resolve(_candidate("Sprint Won"), evidence)

    assert outcome.match_lineup_id is not None
    assert REVIEW_LOW_ACTOR_MARGIN not in outcome.gate_outcomes


def test_margin_gate_blocks_a_close_runner_up_when_enabled() -> None:
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, runner_up_margin=0.0188)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcome = _resolve(_candidate("Sprint Won"), evidence, matcher=matcher)

    assert outcome.match_lineup_id is None
    assert outcome.review_reasons == [REVIEW_LOW_ACTOR_MARGIN]


def test_margin_gate_passes_a_clear_runner_up_when_enabled() -> None:
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, runner_up_margin=0.1187)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcome = _resolve(_candidate("Steal"), evidence, matcher=matcher)

    assert outcome.match_lineup_id is not None
    assert outcome.gate_outcomes[REVIEW_LOW_ACTOR_MARGIN] is False


def test_margin_gate_never_blocks_a_single_scored_tracklet() -> None:
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, runner_up_margin=None)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcome = _resolve(_candidate("Steal"), evidence, matcher=matcher)

    assert outcome.match_lineup_id is not None


def test_margin_gate_needs_actor_evidence() -> None:
    signals = GateSignals(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcomes = evaluate_gates(_candidate("Steal"), PROFILE, None, signals)

    assert REVIEW_LOW_ACTOR_MARGIN not in outcomes


def test_all_blocking_gates_report_their_reasons_in_a_stable_order() -> None:
    evidence = ActorEvidence(0.1, TeamClass.TRACKED, runner_up_margin=0.0)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcome = _resolve(
        _oriented("Goal", "left_goal", "left"),
        evidence,
        matcher=matcher,
        conflicting_event_nearby=True,
    )

    assert outcome.review_reasons == [
        REVIEW_WEAK_ACTOR_MATCH,
        REVIEW_SHOT_ACTOR_AMBIGUOUS,
        REVIEW_CONFLICTING_EVENT_NEARBY,
        REVIEW_GOAL_SIDE_INCONSISTENT,
        REVIEW_LOW_ACTOR_MARGIN,
    ]


def test_goalkeeper_role_events_bypass_the_new_gates() -> None:
    # Goal conceded is shot-class but goalkeeper-role (#180 attributes it).
    conceded = _candidate("Goal", False)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.GOALKEEPER, runner_up_margin=0.0)

    outcome = _resolve(conceded, evidence, matcher=matcher, conflicting_event_nearby=True, number=1)

    assert outcome.match_lineup_id is not None
    for gate in (*NEW_GATES, REVIEW_LOW_ACTOR_MARGIN):
        assert gate not in outcome.gate_outcomes


def test_gates_never_promote_an_event_already_in_review() -> None:
    # v3 e45: wrong cap behind a weak actor match stays in review with the new gates.
    evidence = ActorEvidence(0.3163, TeamClass.TRACKED, runner_up_margin=0.2)

    outcome = _resolve(_candidate("Goal"), evidence, number=12)

    assert outcome.match_lineup_id is None
    assert REVIEW_WEAK_ACTOR_MATCH in outcome.review_reasons


def test_low_cap_confidence_event_stays_in_review() -> None:
    # v3 e17: the cap reading was below the confidence floor.
    cap_result = CapResolutionResult(
        resolved_cap_number=11, confidence=0.4, candidate_scores={11: 0.4}
    )

    outcome = LineupMatcher().resolve(
        _candidate("Goal"),
        cap_result,
        make_context(),
        MIN_CAP_CONFIDENCE,
        actor_evidence=ActorEvidence(0.4239, TeamClass.TRACKED),
    )

    assert outcome.match_lineup_id is None
    assert "LOW_CAP_CONFIDENCE" in outcome.review_reasons


def test_definition_ids_used_by_the_gates_are_the_system_ids() -> None:
    assert PROFILE.goal_side_rules[SHOT_ON_GOAL].expected_goal == "attacked"
    assert STEAL not in PROFILE.goal_side_rules


# ------------------------------------------------------------------ non-possession actor (#235)

NON_POSSESSION_EVENTS = [
    ("Sprint Lost", False),
    ("Player Beaten", False),
    ("Field Block", True),
    ("Exclusion", False),
    ("Exclusion Earned", True),
    ("Offensive Foul", False),
    ("Red Card", False),
    ("Timeout", True),
]


@pytest.mark.parametrize(("name", "is_positive"), NON_POSSESSION_EVENTS)
def test_non_possession_actor_is_ambiguous(name: str, is_positive: bool) -> None:
    assert non_possession_actor_ambiguous(_candidate(name, is_positive), PROFILE) is True


@pytest.mark.parametrize(
    ("name", "is_positive"),
    [
        ("Sprint Won", True),
        ("Steal", True),
        ("Turnover", False),
        ("Goal", True),
        ("Shot Blocked", False),
        ("Save", True),
    ],
)
def test_possession_and_goalkeeper_actors_are_not_ambiguous(name: str, is_positive: bool) -> None:
    assert non_possession_actor_ambiguous(_candidate(name, is_positive), PROFILE) is False


@pytest.mark.parametrize(("name", "is_positive"), NON_POSSESSION_EVENTS)
def test_neutral_profile_has_no_non_possession_actors(name: str, is_positive: bool) -> None:
    candidate = _candidate(name, is_positive)

    assert non_possession_actor_ambiguous(candidate, DefaultProfile()) is False
    outcomes = evaluate_gates(candidate, DefaultProfile(), None)
    assert outcomes[REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS] is False


def test_non_possession_gate_leaves_goalkeeper_role_events_alone() -> None:
    class _OverlappingProfile(WaterPoloProfile):
        """A profile that wrongly lists a goalkeeper event as a non-possession one."""

        _NON_POSSESSION_ACTOR_EVENT_IDS = frozenset({SAVE})

    assert non_possession_actor_ambiguous(_candidate("Save"), _OverlappingProfile()) is False


@pytest.mark.parametrize("has_ball_evidence", [False, True, None])
def test_sprint_lost_stays_in_review_with_its_ranked_candidates(
    has_ball_evidence: bool | None,
) -> None:
    # v5 e37: two tiles read #10 at 0.95, but the beaten sprinter was #12.
    cap_result = CapResolutionResult(
        resolved_cap_number=10, confidence=0.95, candidate_scores={12: 0.4, 10: 0.95}
    )
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, has_ball_evidence=has_ball_evidence)

    outcome = LineupMatcher().resolve(
        _candidate("Sprint Lost", False),
        cap_result,
        make_context(),
        MIN_CAP_CONFIDENCE,
        actor_evidence=evidence,
    )

    assert outcome.match_lineup_id is None
    assert outcome.resolved_cap_number is None
    assert outcome.needs_review is True
    assert outcome.review_reasons == [REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS]
    assert outcome.gate_outcomes[REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS] is True
    assert [c.cap_number for c in outcome.candidate_lineup_ids] == [10, 12]
    assert outcome.cap_confidence == 0.95


@pytest.mark.parametrize(("name", "is_positive"), [("Red Card", False), ("Timeout", True)])
def test_red_card_and_timeout_are_never_auto_confirmed(name: str, is_positive: bool) -> None:
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, has_ball_evidence=True)

    outcome = _resolve(_candidate(name, is_positive), evidence)

    assert outcome.match_lineup_id is None
    assert outcome.needs_review is True
    assert outcome.review_reasons == [REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS]


def test_sprint_won_without_ball_evidence_still_auto_confirms() -> None:
    # v5 e17: a correct auto-confirm whose tracklet was never near the ball.
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, has_ball_evidence=False)

    outcome = _resolve(_candidate("Sprint Won"), evidence)

    assert outcome.match_lineup_id is not None
    assert outcome.resolved_cap_number == 7
    assert outcome.needs_review is False
    assert outcome.review_reasons == []
    assert outcome.gate_outcomes[REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS] is False
    assert REVIEW_BALL_EVIDENCE_MISSING not in outcome.gate_outcomes


def test_non_possession_reason_follows_the_other_event_level_gates() -> None:
    evidence = ActorEvidence(0.1, TeamClass.TRACKED, runner_up_margin=0.0)
    matcher = LineupMatcher(min_actor_margin=SIMULATED_MIN_ACTOR_MARGIN)

    outcome = _resolve(
        _candidate("Sprint Lost", False), evidence, matcher=matcher, conflicting_event_nearby=True
    )

    assert outcome.review_reasons == [
        REVIEW_WEAK_ACTOR_MATCH,
        REVIEW_CONFLICTING_EVENT_NEARBY,
        REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
        REVIEW_LOW_ACTOR_MARGIN,
    ]


# ------------------------------------------------------------------ actor matcher margin


def test_actor_matcher_exposes_the_runner_up_margin() -> None:
    result = _match(
        [_tracklet(1, "White team"), _tracklet(2, "White team", (170.0, 100.0, 270.0, 220.0))]
    )

    assert result.matched is not None
    scores = sorted((b.final_score for b in result.breakdowns if b.final_score), reverse=True)
    assert result.matched.runner_up_margin == pytest.approx(scores[0] - scores[1], abs=1e-4)
    assert result.matched.runner_up_margin > 0


def test_actor_matcher_margin_is_none_for_a_single_scored_tracklet() -> None:
    result = _match([_tracklet(1, "White team")])

    assert result.matched is not None
    assert result.matched.runner_up_margin is None


# ------------------------------------------------------------------ settings and pipeline


def test_margin_setting_is_off_by_default() -> None:
    assert Settings(_env_file=None).pass2_min_actor_margin is None


@pytest.mark.parametrize("raw", ["", "none", "null"])
def test_empty_margin_setting_means_off(raw: str) -> None:
    assert Settings(_env_file=None, pass2_min_actor_margin=raw).pass2_min_actor_margin is None


def test_margin_setting_rejects_out_of_range_values() -> None:
    with pytest.raises(ValueError, match="pass2_min_actor_margin"):
        Settings(_env_file=None, pass2_min_actor_margin=1.5)


class _ConflictingStealsPass1(BasePass1Analyzer):
    """Two steals 0.5 s apart and one isolated steal (none of them a shot)."""

    TIMES_SEC = (40.0, 40.5, 120.0)

    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        return Pass1ChunkResult(
            period_events=[
                Pass1RawEvent(
                    time_sec=time_sec,
                    prompt_code=CODE_STEAL,
                    period_number=1,
                    actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65],
                    confidence=0.93,
                )
                for time_sec in self.TIMES_SEC
            ],
        )


def _run_pipeline(request: AnalyzeJobRequest, tmp_path: Path, **settings):
    orchestrator = _orchestrator_with(tmp_path, pass1=_ConflictingStealsPass1(), **settings)
    return orchestrator.run(request)


def test_pipeline_sends_both_events_of_a_conflict_to_review(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    draft = _run_pipeline(sample_job_request, tmp_path)

    by_time = {event.video_time_sec: event for event in draft.events}
    assert sorted(by_time) == list(_ConflictingStealsPass1.TIMES_SEC)
    for time_sec in (40.0, 40.5):
        assert by_time[time_sec].match_lineup_id is None
        assert REVIEW_CONFLICTING_EVENT_NEARBY in by_time[time_sec].review_reasons
    assert by_time[120.0].match_lineup_id is not None
    assert REVIEW_CONFLICTING_EVENT_NEARBY not in by_time[120.0].review_reasons


def test_pipeline_wires_the_margin_setting_into_the_lineup_matcher(tmp_path: Path) -> None:
    orchestrator = _orchestrator_with(tmp_path, pass2_min_actor_margin=0.05)

    assert orchestrator._lineup_matcher._min_actor_margin == 0.05
