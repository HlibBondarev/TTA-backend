"""Pass 2 guardrails of #207: ball evidence gate, review flags and their pipeline wiring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.support import make_candidate, make_context
from tests.test_orchestrator_and_api import FieldPlayerPass1Analyzer, _orchestrator_with
from video_analyzer.eval.actor_gate_replay import record_ball_evidence, replay_actor_gates
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.actor_matcher import (
    ActorMatchResult,
    BallEvidence,
    CandidateBreakdown,
    MatchedTracklet,
)
from video_analyzer.pass2.assist_scorer_guard import (
    AssistScorerDecision,
    RankedActor,
    SamePlayerBasis,
    SamePlayerCheck,
)
from video_analyzer.pass2.auto_confirm_gates import ball_evidence_missing
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.failure_reasons import (
    REVIEW_ASSIST_SAME_AS_SCORER,
    REVIEW_BALL_EVIDENCE_MISSING,
    REVIEW_SHOT_DIRECTION_INCONSISTENT,
)
from video_analyzer.pass2.lineup_matcher import (
    ActorEvidence,
    LineupMatcher,
    LineupMatchOutcome,
    flag_for_review,
)
from video_analyzer.pass2.refined_matching import (
    RefinedCandidate,
    RefinedMatch,
    TimeRefinement,
)
from video_analyzer.pass2.shot_direction import ShotDirectionCheck, ShotDirectionStatus
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.pipeline.orchestrator import (
    VideoAnalysisOrchestrator,
    _CapOutcome,
    _Pass2Context,
    _PreparedEvent,
)
from video_analyzer.schemas.draft import CandidateLineup
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport.profile import Pass2Window, WaterPoloProfile

PROFILE = WaterPoloProfile()
GOOD_SCORE = 0.6
MIN_CAP_CONFIDENCE = 0.6
CAP = 7
TURNOVER_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f64"
STEAL_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f51"


def _candidate(name: str, is_positive: bool = True) -> Pass1EventCandidate:
    return make_candidate(make_context(), name, is_positive)


def _resolve(candidate: Pass1EventCandidate, has_ball_evidence: bool | None):
    cap = CapResolutionResult(
        resolved_cap_number=CAP, confidence=0.95, candidate_scores={CAP: 0.95}
    )
    evidence = ActorEvidence(GOOD_SCORE, TeamClass.TRACKED, None, has_ball_evidence)
    return LineupMatcher().resolve(
        candidate, cap, make_context(), MIN_CAP_CONFIDENCE, actor_evidence=evidence
    )


# ------------------------------------------------------------------ BALL_EVIDENCE_MISSING


def test_ball_action_without_ball_evidence_goes_to_review() -> None:
    outcome = _resolve(_candidate("Turnover", is_positive=False), has_ball_evidence=False)

    assert outcome.match_lineup_id is None
    assert outcome.needs_review
    assert outcome.review_reasons == [REVIEW_BALL_EVIDENCE_MISSING]
    assert outcome.gate_outcomes[REVIEW_BALL_EVIDENCE_MISSING] is True
    assert outcome.candidate_lineup_ids[0].cap_number == CAP


def test_ball_action_with_ball_evidence_auto_confirms() -> None:
    outcome = _resolve(_candidate("Turnover", is_positive=False), has_ball_evidence=True)

    assert outcome.match_lineup_id is not None
    assert not outcome.needs_review
    assert outcome.gate_outcomes[REVIEW_BALL_EVIDENCE_MISSING] is False


def test_unknown_ball_evidence_does_not_evaluate_the_gate() -> None:
    outcome = _resolve(_candidate("Turnover", is_positive=False), has_ball_evidence=None)

    assert outcome.match_lineup_id is not None
    assert REVIEW_BALL_EVIDENCE_MISSING not in outcome.gate_outcomes


def test_event_that_is_not_a_ball_action_ignores_the_ball_evidence() -> None:
    outcome = _resolve(_candidate("Steal"), has_ball_evidence=False)

    assert outcome.match_lineup_id is not None
    assert REVIEW_BALL_EVIDENCE_MISSING not in outcome.gate_outcomes


@pytest.mark.parametrize(
    ("name", "is_positive", "evidence", "expected"),
    [
        ("Turnover", False, False, True),
        ("Turnover", False, True, False),
        ("Assist", True, False, True),
        ("Turnover", False, None, None),
        ("Steal", True, False, None),
    ],
)
def test_ball_evidence_missing_applies_to_ball_actions_only(
    name: str, is_positive: bool, evidence: bool | None, expected: bool | None
) -> None:
    assert ball_evidence_missing(_candidate(name, is_positive), PROFILE, evidence) is expected


# ------------------------------------------------------------------ live ball evidence


def _tracklet(track_id: int = 3) -> Tracklet:
    observation = TrackletObservation(0, 10.0, (0.0, 0.0, 10.0, 20.0), 0.9, "player")
    return Tracklet(track_id, [observation])


def _match_result(
    bonus: float, refined: RefinedMatch | None = None, track_id: int = 3
) -> ActorMatchResult:
    tracklet = _tracklet(track_id)
    return ActorMatchResult(
        matched=MatchedTracklet(tracklet, 0.5, tracklet.observations[0]),
        breakdowns=[CandidateBreakdown(track_id, ball_bonus=bonus, final_score=0.5)],
        refined=refined,
    )


def _refined(track_id: int, possession: float, origin: float) -> RefinedMatch:
    time = TimeRefinement(10.0, 10.0, "PASS1", Pass2Window.symmetric(2.5))
    candidate = RefinedCandidate(track_id, 0.3, 1.0, possession, origin, 0.0, 0.3)
    return RefinedMatch(time, (candidate,))


def test_no_pick_has_no_ball_evidence() -> None:
    assert ActorMatchResult(matched=None).ball_evidence() is None


def test_ball_bonus_is_ball_evidence() -> None:
    evidence = _match_result(bonus=0.05).ball_evidence()

    assert evidence == BallEvidence(ball_bonus=0.05)
    assert evidence.present


def test_zero_ball_bonus_without_refinement_is_missing_evidence() -> None:
    evidence = _match_result(bonus=0.0).ball_evidence()

    assert evidence is not None
    assert not evidence.present
    assert evidence.to_debug_dict()["present"] is False


@pytest.mark.parametrize(("possession", "origin"), [(0.5, 0.0), (0.0, 1.0)])
def test_a_carrier_vote_is_ball_evidence(possession: float, origin: float) -> None:
    evidence = _match_result(0.0, _refined(3, possession, origin)).ball_evidence()

    assert evidence is not None
    assert evidence.present


def test_another_tracklets_carrier_vote_is_not_the_picks_evidence() -> None:
    evidence = _match_result(0.0, _refined(9, 1.0, 1.0)).ball_evidence()

    assert evidence == BallEvidence()
    assert not evidence.present


# ------------------------------------------------------------------ replay records


def _record(matched: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
    return {"eventIndex": 1, "matchedTracklet": matched, **extra}


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_record({"trackId": 3, "ballEvidence": {"present": True}}), True),
        (_record({"trackId": 3}, candidates=[{"trackId": 3, "ballBonus": 0.0}]), False),
        (_record({"trackId": 3}, candidates=[{"trackId": 3, "ballBonus": 0.02}]), True),
        (
            _record(
                {"trackId": 3},
                candidates=[{"trackId": 3, "ballBonus": 0.0}],
                refinedMatch={"candidates": [{"trackId": 3, "possession": 0.4, "origin": 0}]},
            ),
            True,
        ),
        (_record({"trackId": 3}, candidates=[{"trackId": 3, "finalScore": 0.5}]), None),
        (_record(None), None),
    ],
)
def test_record_ball_evidence(record: dict[str, Any], expected: bool | None) -> None:
    assert record_ball_evidence(record) is expected


def _v4_like_draft(definition_id: str, name: str) -> dict[str, Any]:
    return {
        "events": [
            {
                "eventDefinitionId": definition_id,
                "eventName": name,
                "isPositive": False,
                "isShot": False,
                "periodNumber": 2,
                "videoTimeSec": 885.0,
                "matchLineupId": str(uuid4()),
                "resolvedCapNumber": CAP,
                "needsReview": False,
                "reviewReasons": [],
            }
        ],
        "timeAnchors": [],
    }


def _v4_like_record(ball_bonus: float) -> dict[str, Any]:
    return {
        "eventIndex": 1,
        "matchedTracklet": {"trackId": 3, "matchScore": 0.3835, "teamClass": "tracked"},
        "candidates": [{"trackId": 3, "finalScore": 0.3835, "ballBonus": ball_bonus}],
    }


def test_replay_blocks_a_turnover_auto_confirm_without_ball_evidence() -> None:
    replay = replay_actor_gates(
        _v4_like_draft(TURNOVER_ID, "Turnover"), {1: _v4_like_record(0.0)}, PROFILE
    )

    assert replay.rows[0].blocked_by == (REVIEW_BALL_EVIDENCE_MISSING,)
    assert replay.kept_rows == []


def test_replay_keeps_a_turnover_auto_confirm_near_the_ball() -> None:
    replay = replay_actor_gates(
        _v4_like_draft(TURNOVER_ID, "Turnover"), {1: _v4_like_record(0.04)}, PROFILE
    )

    assert replay.rows[0].blocked_by == ()


def test_replay_ignores_ball_evidence_on_events_that_are_not_ball_actions() -> None:
    replay = replay_actor_gates(
        _v4_like_draft(STEAL_ID, "Steal"), {1: _v4_like_record(0.0)}, PROFILE
    )

    assert replay.rows[0].blocked_by == ()


# ------------------------------------------------------------------ review flags


def _outcome(**overrides: Any) -> LineupMatchOutcome:
    values: dict[str, Any] = {
        "match_lineup_id": uuid4(),
        "resolved_cap_number": CAP,
        "cap_confidence": 0.95,
        "candidate_lineup_ids": [
            CandidateLineup(match_lineup_id=uuid4(), cap_number=CAP, score=0.9, reason="OCR")
        ],
        "needs_review": False,
        "review_reasons": [],
        "gate_outcomes": {"WEAK_ACTOR_MATCH": False},
    }
    values.update(overrides)
    return LineupMatchOutcome(**values)


def test_flag_for_review_clears_the_auto_confirm_and_records_the_gate() -> None:
    flagged = flag_for_review(_outcome(), REVIEW_SHOT_DIRECTION_INCONSISTENT)

    assert flagged.match_lineup_id is None
    assert flagged.resolved_cap_number is None
    assert flagged.needs_review
    assert flagged.review_reasons == [REVIEW_SHOT_DIRECTION_INCONSISTENT]
    assert flagged.gate_outcomes == {
        "WEAK_ACTOR_MATCH": False,
        REVIEW_SHOT_DIRECTION_INCONSISTENT: True,
    }
    assert flagged.candidate_lineup_ids[0].cap_number == CAP


def test_flag_for_review_adds_a_reason_once_and_can_replace_the_candidates() -> None:
    outcome = _outcome(review_reasons=[REVIEW_ASSIST_SAME_AS_SCORER])

    flagged = flag_for_review(outcome, REVIEW_ASSIST_SAME_AS_SCORER, candidates=[])

    assert flagged.review_reasons == [REVIEW_ASSIST_SAME_AS_SCORER]
    assert flagged.candidate_lineup_ids == []


def test_lineup_candidates_leave_out_the_excluded_caps_before_the_cut() -> None:
    context = make_context()
    numbers = [entry.number for entry in context.lineup]

    candidates = LineupMatcher().lineup_candidates(
        _candidate("Assist"), context, frozenset(numbers[:2]), max_candidates=3
    )

    assert [c.cap_number for c in candidates] == numbers[2:5]


# ------------------------------------------------------------------ orchestrator wiring


def _prepared(index: int, candidate: Pass1EventCandidate, **fields: Any) -> _PreparedEvent:
    return _PreparedEvent(event_index=index, candidate=candidate, has_spatial_hint=True, **fields)


def _ctx(request: AnalyzeJobRequest, pairs: tuple[tuple[int, int], ...] = ()) -> _Pass2Context:
    return _Pass2Context(
        video_path=Path("match.mp4"),
        probe=None,  # type: ignore[arg-type]
        request=request,
        analysis=make_context(),
        allowed_caps=[],
        cap_color_hint=None,
        cancel_event=None,
        debug_dir=None,
        scorer_pairs=pairs,
    )


def _inconsistent_shot() -> ShotDirectionCheck:
    return ShotDirectionCheck(ShotDirectionStatus.EVALUATED, "right", None, 0.3, inconsistent=True)


def _decision(same: bool) -> AssistScorerDecision:
    check = SamePlayerCheck(SamePlayerBasis.BOX, same, 9, 9 if same else 0)
    fallback = RankedActor(1, 0.7, TeamClass.TRACKED) if same else None
    return AssistScorerDecision(2, check, 11, fallback, frozenset({CAP}))


def test_shot_flying_away_from_its_goal_is_flagged(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    orchestrator = _orchestrator_with(tmp_path)
    item = _prepared(1, _candidate("Shot on Goal"), shot_direction=_inconsistent_shot())

    lineup = orchestrator._apply_guardrails(_outcome(), item, _ctx(sample_job_request), None)

    assert lineup.match_lineup_id is None
    assert lineup.review_reasons == [REVIEW_SHOT_DIRECTION_INCONSISTENT]


def test_consistent_shot_and_distinct_assist_change_nothing(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    orchestrator = _orchestrator_with(tmp_path)
    consistent = ShotDirectionCheck(ShotDirectionStatus.EVALUATED, "right", None, -0.3)
    item = _prepared(1, _candidate("Assist"), shot_direction=consistent)
    outcome = _outcome()

    lineup = orchestrator._apply_guardrails(
        outcome, item, _ctx(sample_job_request), _decision(False)
    )

    assert lineup == outcome


def test_assist_on_the_scorer_is_flagged_without_the_scorer_cap(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    orchestrator = _orchestrator_with(tmp_path)
    item = _prepared(1, _candidate("Assist"))

    lineup = orchestrator._apply_guardrails(
        _outcome(), item, _ctx(sample_job_request), _decision(True)
    )

    assert lineup.match_lineup_id is None
    assert lineup.review_reasons == [REVIEW_ASSIST_SAME_AS_SCORER]
    assert lineup.candidate_lineup_ids
    assert CAP not in {c.cap_number for c in lineup.candidate_lineup_ids}


def test_guardrail_debug_records_both_decisions() -> None:
    item = _prepared(1, _candidate("Shot on Goal"), shot_direction=_inconsistent_shot())

    debug = VideoAnalysisOrchestrator._guardrail_debug(item, _decision(True))

    assert debug is not None
    assert debug["shotDirection"]["inconsistent"] is True
    assert debug["assistScorer"]["fallbackTrackId"] == 1


def test_guardrail_debug_is_none_when_no_guardrail_applies() -> None:
    assert (
        VideoAnalysisOrchestrator._guardrail_debug(_prepared(1, _candidate("Steal")), None) is None
    )


def _boxed_result(track_id: int, box: tuple[float, float, float, float]) -> ActorMatchResult:
    observations = [
        TrackletObservation(index, 10.0 + index * 0.25, box, 0.9, "player") for index in range(6)
    ]
    tracklet = Tracklet(track_id, observations)
    return ActorMatchResult(
        matched=MatchedTracklet(tracklet, 0.8, observations[0]),
        breakdowns=[CandidateBreakdown(track_id, final_score=0.8)],
    )


def test_assist_scorer_decisions_compare_each_linked_pair(
    sample_job_request: AnalyzeJobRequest,
) -> None:
    box = (100.0, 100.0, 140.0, 180.0)
    assist = _prepared(1, _candidate("Assist"), match_result=_boxed_result(11, box))
    goal = _prepared(2, _candidate("Goal"), match_result=_boxed_result(2, box))
    ctx = _ctx(sample_job_request, pairs=((0, 1),))

    decisions = VideoAnalysisOrchestrator._assist_scorer_decisions(
        [assist, goal], [_CapOutcome(), _CapOutcome()], ctx
    )

    assert list(decisions) == [0]
    assert decisions[0].flagged
    assert decisions[0].goal_event_index == 2
    assert decisions[0].fallback is None


def test_context_keeps_the_evidence_of_linked_goals_only(
    sample_job_request: AnalyzeJobRequest,
) -> None:
    ctx = _ctx(sample_job_request, pairs=((0, 3),))

    assert ctx.needs_scorer_evidence(4)
    assert not ctx.needs_scorer_evidence(1)


def test_pipeline_sends_a_turnover_without_ball_evidence_to_review(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    orchestrator = _orchestrator_with(tmp_path, pass1=FieldPlayerPass1Analyzer())
    debug_dir = tmp_path / "debug"

    draft = orchestrator.run(sample_job_request, debug_dir=debug_dir)

    steal, turnover = draft.events
    assert steal.match_lineup_id is not None
    assert turnover.match_lineup_id is None
    assert REVIEW_BALL_EVIDENCE_MISSING in turnover.review_reasons
    payload = json.loads((debug_dir / "event_002_pass2.json").read_text(encoding="utf-8"))
    assert payload["gates"][REVIEW_BALL_EVIDENCE_MISSING] is True
    assert payload["matchedTracklet"]["ballEvidence"]["present"] is False


def _cap(color: str) -> _CapOutcome:
    reading = CapResolutionResult(resolved_cap_number=14, confidence=0.95, observed_cap_color=color)
    return _CapOutcome(cap_result=reading)


@pytest.mark.parametrize(
    ("goal_color", "basis", "flagged"),
    [("white", SamePlayerBasis.CAP, True), ("blue", SamePlayerBasis.BOX, False)],
)
def test_assist_scorer_decisions_ignore_a_cap_the_color_guard_rejects(
    sample_job_request: AnalyzeJobRequest, goal_color: str, basis: SamePlayerBasis, flagged: bool
) -> None:
    assist = _prepared(
        1, _candidate("Assist"), match_result=_boxed_result(11, (300.0, 100.0, 340.0, 180.0))
    )
    goal = _prepared(
        2, _candidate("Goal"), match_result=_boxed_result(2, (100.0, 100.0, 140.0, 180.0))
    )
    ctx = _ctx(sample_job_request, pairs=((0, 1),))

    decisions = VideoAnalysisOrchestrator._assist_scorer_decisions(
        [assist, goal], [_cap("white"), _cap(goal_color)], ctx
    )

    assert decisions[0].check.basis == basis
    assert decisions[0].flagged is flagged
