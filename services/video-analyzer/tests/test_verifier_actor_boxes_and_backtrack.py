"""Actor boxes from verifier relabels and goal back-tracking, and the null-first prompt (#213)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from google.genai import types

from tests.support import find_definition, make_candidate, make_context
from tests.test_verifier import _event, _run, _verdict, _verifier
from video_analyzer.debug.models import (
    GoalCauseArtifactRecord,
    GoalCausesArtifact,
    VerdictArtifactRecord,
    VerdictsArtifact,
)
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.pass1.bbox import clip_time_to_video_time, normalize_bbox
from video_analyzer.pass1.deduplicator import EventDeduplicator
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.actor_matcher import ActorMatcher, spatial_hint_time
from video_analyzer.pass2.refined_matching import (
    BoxSample,
    EventHint,
    FrameEvidence,
    TrackEvidence,
    refine_match,
)
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.time_anchoring import event_hint
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.apply import apply_event_verdict, verifier_actor_hint
from video_analyzer.verifier.goal_backtrack import (
    GoalBacktrackRequest,
    apply_goal_causes,
    build_backtrack_requests,
)
from video_analyzer.verifier.goal_backtrack_prompt import (
    CONCEDED_GOAL_RULE,
    NULL_CAUSE_CASES,
    SCORED_GOAL_RULE,
    build_backtrack_clip_header,
    build_backtrack_prompt,
    build_backtrack_response_schema,
)
from video_analyzer.verifier.models import (
    RELABEL_REJECTED_REASON,
    GoalCauseBatchResponse,
    GoalCauseOutcome,
    GoalCauseStatus,
    GoalCauseVerdict,
    VerificationResult,
    VerifierBatchResponse,
    VerifierVerdict,
)
from video_analyzer.verifier.prompt import (
    ClipDescriptor,
    build_verifier_prompt,
    build_verifier_response_schema,
)

PROFILE = WaterPoloProfile()
BOX = [0.375, 0.3, 0.625, 0.7]
GOAL_SEC = 100.0
CLIP_START_SEC = GOAL_SEC - 10.0
CLIP_END_SEC = GOAL_SEC + 1.0
# A goal time that must never leak into a prompt.
LEAK_GOAL_SEC = 1383.5

ASSIST_CRITERIA = "a clear teammate pass that directly sets up the scoring shot"
EXCLUSION_EARNED_CRITERIA = "OPPONENT player is excluded for a non-technical foul"
EXCLUSION_CRITERIA = "TRACKED player is excluded and swims to the re-entry area"
PLAYER_BEATEN_CRITERIA = "visibly beaten 1v1"
TURNOVER_CRITERIA = "loss of possession that directly starts the scoring attack"
POSITIVE_ONLY = (ASSIST_CRITERIA, EXCLUSION_EARNED_CRITERIA, SCORED_GOAL_RULE)
NEGATIVE_ONLY = (
    EXCLUSION_CRITERIA,
    PLAYER_BEATEN_CRITERIA,
    TURNOVER_CRITERIA,
    CONCEDED_GOAL_RULE,
)

FRAME_W, FRAME_H = 400, 300
TARGET_PX = (150.0, 90.0, 250.0, 210.0)
FAR_PX = (10.0, 10.0, 60.0, 80.0)
HINT = [150 / FRAME_W, 90 / FRAME_H, 250 / FRAME_W, 210 / FRAME_H]


@pytest.fixture
def context() -> AnalysisContext:
    return make_context()


def _goal(context: AnalysisContext, conceded: bool, time_sec: float = GOAL_SEC):
    return make_candidate(context, "Goal", is_positive=not conceded, time_sec=time_sec)


def _request(context: AnalysisContext, goal: Pass1EventCandidate) -> GoalBacktrackRequest:
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [goal])
    assert len(requests) == 1
    return requests[0]


def _batch_text(context: AnalysisContext, goals: list[Pass1EventCandidate]) -> str:
    requests = build_backtrack_requests(PROFILE, context.event_catalog, goals)
    headers = [build_backtrack_clip_header(request) for request in requests]
    return "\n".join([*headers, build_backtrack_prompt(context, requests)])


def _code(context: AnalysisContext, name: str, positive: bool) -> str:
    return find_definition(context, name, positive).prompt_code


# ------------------------------------------------------------------ shared box helper


@pytest.mark.parametrize(
    "bbox",
    [
        None,
        [],
        [0.1, 0.2, 0.3],
        [0.1, 0.2, 0.3, 0.4, 0.5],
        [0.5, 0.2, 0.3, 0.4],
        [0.1, 0.6, 0.3, 0.4],
        [0.1, 0.2, 0.1, 0.4],
        [0.1, math.nan, 0.3, 0.4],
        [0.1, 0.2, math.inf, 0.4],
        [1.5, 1.2, 2.0, 3.0],
        "abcd",
        [0.1, "x", 0.3, 0.4],
    ],
)
def test_normalize_bbox_discards_malformed_boxes(bbox: Any) -> None:
    assert normalize_bbox(bbox) is None


def test_normalize_bbox_clamps_and_rounds_a_valid_box() -> None:
    assert normalize_bbox([-0.1, 0.123456, 0.5, 1.2]) == [0.0, 0.1235, 0.5, 1.0]


def test_deduplicator_reuses_the_shared_box_helper() -> None:
    assert EventDeduplicator._normalize_bbox([0.1, 0.2, 0.3, 0.4]) == [0.1, 0.2, 0.3, 0.4]
    assert EventDeduplicator._normalize_bbox([0.3, 0.2, 0.1, 0.4]) is None


@pytest.mark.parametrize(
    ("offset", "expected"),
    [(0.0, 90.0), (4.25, 94.25), (11.0, 101.0), (11.01, None), (-0.5, None), (None, None)],
)
def test_clip_time_to_video_time_keeps_only_in_clip_offsets(
    offset: float | None, expected: float | None
) -> None:
    assert clip_time_to_video_time(offset, CLIP_START_SEC, CLIP_END_SEC) == expected


# ------------------------------------------------------------------ verdict schema and parsing


def test_verifier_response_schema_asks_for_a_nullable_actor_box_and_time() -> None:
    verdict = build_verifier_response_schema(types).properties["verdicts"].items

    box = verdict.properties["actor_bbox_normalized"]
    time_sec = verdict.properties["actor_time_sec"]
    assert box.type == types.Type.ARRAY
    assert box.items.type == types.Type.NUMBER
    assert box.nullable is True
    assert time_sec.type == types.Type.NUMBER
    assert time_sec.nullable is True
    assert {"actor_bbox_normalized", "actor_time_sec"} <= set(verdict.required)


def test_backtrack_response_schema_asks_for_a_nullable_actor_box_and_time() -> None:
    answer = build_backtrack_response_schema(types).properties["verdicts"].items

    box = answer.properties["actor_bbox_normalized"]
    time_sec = answer.properties["actor_time_sec"]
    assert box.type == types.Type.ARRAY
    assert box.items.type == types.Type.NUMBER
    assert box.nullable is True
    assert time_sec.type == types.Type.NUMBER
    assert time_sec.nullable is True


def test_verifier_verdict_parses_the_actor_box_and_time() -> None:
    payload = {
        "verdicts": [_verdict(3, verdict="relabel", actor_bbox_normalized=BOX, actor_time_sec=2.5)]
    }

    verdict = VerifierBatchResponse.model_validate(payload).verdicts[0]

    assert verdict.actor_bbox_normalized == BOX
    assert verdict.actor_time_sec == pytest.approx(2.5)


def test_goal_cause_verdict_parses_the_actor_box_and_time() -> None:
    payload = {
        "verdicts": [
            {
                "item_id": 1,
                "cause_prompt_code": "EVT_01_A_POS",
                "cause_offset_sec": 6.0,
                "confidence": 0.8,
                "actor_bbox_normalized": BOX,
                "actor_time_sec": 5.5,
            }
        ]
    }

    answer = GoalCauseBatchResponse.model_validate(payload).verdicts[0]

    assert answer.actor_bbox_normalized == BOX
    assert answer.actor_time_sec == pytest.approx(5.5)


@pytest.mark.parametrize("bad_time", [-1.0, math.nan, math.inf])
def test_an_invalid_actor_time_is_discarded_without_rejecting_the_verdict(
    bad_time: float,
) -> None:
    verdict = VerifierVerdict(item_id=1, verdict="keep", confidence=0.8, actor_time_sec=bad_time)
    answer = GoalCauseVerdict(item_id=1, confidence=0.8, actor_time_sec=bad_time)

    assert verdict.actor_time_sec is None
    assert answer.actor_time_sec is None


MALFORMED_BOXES = [
    [0.1, 0.2, 0.3],
    [0.1, 0.2, 0.3, 0.4, 0.5],
    [0.1, "x", 0.3, 0.4],
    [0.1, True, 0.3, 0.4],
    [0.1, math.nan, 0.3, 0.4],
    [0.1, 0.2, math.inf, 0.4],
    "0.1,0.2,0.3,0.4",
    {"x1": 0.1},
    0.5,
]


@pytest.mark.parametrize("bad_box", MALFORMED_BOXES)
def test_a_malformed_actor_box_is_discarded_without_rejecting_the_verdict(bad_box: Any) -> None:
    verdict = VerifierVerdict.model_validate(_verdict(1, actor_bbox_normalized=bad_box))
    answer = GoalCauseVerdict.model_validate(
        {"item_id": 1, "confidence": 0.5, "actor_bbox_normalized": bad_box}
    )

    assert verdict.actor_bbox_normalized is None
    assert answer.actor_bbox_normalized is None


@pytest.mark.parametrize("bad_box", MALFORMED_BOXES)
def test_a_malformed_actor_box_never_rejects_a_batch(bad_box: Any) -> None:
    verifier_batch = VerifierBatchResponse.model_validate(
        {"verdicts": [_verdict(1, actor_bbox_normalized=bad_box), _verdict(2)]}
    )
    backtrack_batch = GoalCauseBatchResponse.model_validate(
        {"verdicts": [{"item_id": 1, "confidence": 0.5, "actor_bbox_normalized": bad_box}]}
    )

    assert [verdict.item_id for verdict in verifier_batch.verdicts] == [1, 2]
    assert backtrack_batch.verdicts[0].actor_bbox_normalized is None


@pytest.mark.parametrize("box", [BOX, (0.1, 0.2, 0.3, 0.4), [0, 0, 1, 1]])
def test_a_four_number_actor_box_passes_through(box: Any) -> None:
    verdict = VerifierVerdict.model_validate(_verdict(1, actor_bbox_normalized=box))
    answer = GoalCauseVerdict.model_validate(
        {"item_id": 1, "confidence": 0.5, "actor_bbox_normalized": box}
    )

    assert verdict.actor_bbox_normalized == pytest.approx(list(box))
    assert answer.actor_bbox_normalized == pytest.approx(list(box))


def test_verdicts_without_actor_fields_still_parse() -> None:
    verdict = VerifierVerdict.model_validate(_verdict(1))
    answer = GoalCauseVerdict.model_validate({"item_id": 1, "confidence": 0.5})

    assert verdict.actor_bbox_normalized is None
    assert verdict.actor_time_sec is None
    assert answer.actor_bbox_normalized is None
    assert answer.actor_time_sec is None


# ------------------------------------------------------------------ backward-compatible artifacts

_JOB_ID = "7e43a49d-60ca-4c35-9524-13a52926a619"


def test_pre_213_verdicts_artifact_still_loads() -> None:
    payload = {
        "artifactSchemaVersion": 1,
        "jobId": _JOB_ID,
        "artifactType": "verifier_verdicts",
        "verifierEnabled": True,
        "verdicts": [
            {
                "itemId": 1,
                "itemKind": "event",
                "videoTimeSec": 144.0,
                "periodNumber": 1,
                "label": "EVT_10_ASV_POS",
                "clipStartSec": 140.0,
                "clipEndSec": 147.0,
                "fps": 4,
                "status": "verdict",
                "verdict": "relabel",
                "survived": True,
            }
        ],
    }

    record = VerdictsArtifact.model_validate_json(json.dumps(payload)).verdicts[0]

    assert record.actor_bbox_normalized is None
    assert record.actor_time_sec is None


def test_pre_213_goal_causes_artifact_still_loads() -> None:
    payload = {
        "artifactSchemaVersion": 1,
        "jobId": _JOB_ID,
        "artifactType": "verifier_goal_causes",
        "goalCauses": [
            {
                "itemId": 1,
                "goalId": "cand010",
                "goalVideoTimeSec": 229.0,
                "goalEventDefinitionId": str(wp.GOAL_CONCEDED),
                "clipStartSec": 219.0,
                "clipEndSec": 230.0,
                "status": "created",
                "causeId": "goal_cause001",
                "causePromptCode": "EVT_24_PB_NEG",
                "causeEventDefinitionId": str(wp.PLAYER_BEATEN),
                "causeVideoTimeSec": 227.5,
                "confidence": 0.78,
                "rationale": "beaten",
            }
        ],
    }

    record = GoalCausesArtifact.model_validate_json(json.dumps(payload)).goal_causes[0]

    assert record.actor_bbox_normalized is None
    assert record.actor_time_sec is None


def test_artifact_records_round_trip_the_actor_fields() -> None:
    verdict = VerdictArtifactRecord(
        item_id=1,
        item_kind="event",
        video_time_sec=144.0,
        period_number=1,
        label="EVT_10_ASV_POS",
        clip_start_sec=140.0,
        clip_end_sec=147.0,
        fps=4,
        status="verdict",
        survived=True,
        actor_bbox_normalized=BOX,
        actor_time_sec=3.0,
    )
    cause = GoalCauseArtifactRecord(
        item_id=1,
        goal_id="cand001",
        goal_video_time_sec=100.0,
        goal_event_definition_id=wp.GOAL,
        clip_start_sec=90.0,
        clip_end_sec=101.0,
        status="created",
        actor_bbox_normalized=BOX,
        actor_time_sec=95.5,
    )

    verdict_json = verdict.model_dump(mode="json", by_alias=True)
    cause_json = cause.model_dump(mode="json", by_alias=True)

    assert verdict_json["actorBboxNormalized"] == BOX
    assert verdict_json["actorTimeSec"] == pytest.approx(3.0)
    assert cause_json["actorBboxNormalized"] == BOX
    assert cause_json["actorTimeSec"] == pytest.approx(95.5)
    assert VerdictArtifactRecord.model_validate(verdict_json).actor_bbox_normalized == BOX
    assert GoalCauseArtifactRecord.model_validate(cause_json).actor_time_sec == pytest.approx(95.5)


def test_recorder_writes_the_actor_box_of_a_goal_cause(tmp_path: Path) -> None:
    context = make_context()
    goal = _goal(context, conceded=True)
    cause = make_candidate(context, "Player Beaten", is_positive=False, time_sec=96.0)
    outcome = GoalCauseOutcome(
        item_id=1,
        goal_video_time_sec=GOAL_SEC,
        goal_event_definition_id=goal.definition.event_definition_id,
        clip_start_sec=CLIP_START_SEC,
        clip_end_sec=CLIP_END_SEC,
        status=GoalCauseStatus.CREATED,
        cause_video_time_sec=96.0,
        actor_bbox_normalized=list(BOX),
        actor_time_sec=95.5,
        goal_object_id=id(goal),
        cause_object_id=id(cause),
    )
    verification = VerificationResult(
        events=[cause, goal], anchors=[], goal_causes=[outcome], goal_cause_candidates=[cause]
    )

    ReplayRecorder(tmp_path, UUID(int=1)).record_verification([goal], [], verification, True, "m")

    payload = json.loads((tmp_path / "verifier/goal_causes.json").read_text(encoding="utf-8"))
    record = payload["goalCauses"][0]
    assert record["actorBboxNormalized"] == BOX
    assert record["actorTimeSec"] == pytest.approx(95.5)


# ------------------------------------------------------------------ verifier prompt


def test_verifier_prompt_asks_for_the_actor_box_on_relabels(context: AnalysisContext) -> None:
    clip = ClipDescriptor(
        item_id=1,
        is_anchor=False,
        label="`EVT_10_ASV_POS` (Save, POSITIVE)",
        period_number=1,
        candidate_offset_sec=4.0,
        clip_duration_sec=7.0,
    )

    prompt = build_verifier_prompt(context, [clip])

    assert "11. `actor_bbox_normalized` and `actor_time_sec`: on every `relabel`" in prompt
    assert "around the acting player of the FINAL label" in prompt
    assert "seconds from the START of the clip at which that player is inside the box" in prompt
    assert "x1 < x2 and y1 < y2" in prompt
    assert "Return null for both" in prompt


# ------------------------------------------------------------------ apply_event_verdict


def _relabel(code: str, **extra: Any) -> VerifierVerdict:
    return VerifierVerdict.model_validate(
        _verdict(1, verdict="relabel", relabel_prompt_code=code, **extra)
    )


def _catalog(context: AnalysisContext) -> dict[str, Any]:
    return {definition.prompt_code: definition for definition in context.event_catalog}


def _apply(context: AnalysisContext, candidate: Pass1EventCandidate, verdict: VerifierVerdict):
    return apply_event_verdict(
        candidate,
        verdict,
        _catalog(context),
        context.profile,
        "white",
        clip_start_sec=CLIP_START_SEC,
        clip_end_sec=CLIP_END_SEC,
    )


def test_actor_changing_relabel_takes_the_verifier_box_and_absolute_time(
    context: AnalysisContext,
) -> None:
    save = make_candidate(context, "Save", time_sec=94.0, bbox=[0.8, 0.1, 0.9, 0.3])
    verdict = _relabel(_code(context, "Steal", True), actor_bbox_normalized=BOX, actor_time_sec=3.5)

    kept, _ = _apply(context, save, verdict)

    assert kept is not None
    assert kept.definition.event_definition_id == wp.STEAL
    assert kept.actor_bbox_normalized == BOX
    assert kept.actor_time_sec == pytest.approx(CLIP_START_SEC + 3.5)


def test_actor_changing_relabel_with_an_invalid_box_clears_the_stale_box(
    context: AnalysisContext,
) -> None:
    save = make_candidate(context, "Save", time_sec=94.0, bbox=[0.8, 0.1, 0.9, 0.3])
    save.actor_time_sec = 93.0
    verdict = _relabel(
        _code(context, "Steal", True), actor_bbox_normalized=[0.6, 0.2, 0.4, 0.5], actor_time_sec=3
    )

    kept, _ = _apply(context, save, verdict)

    assert kept is not None
    assert kept.actor_bbox_normalized is None
    assert kept.actor_time_sec is None


def test_actor_changing_relabel_with_an_out_of_clip_time_keeps_the_box_at_the_event_time(
    context: AnalysisContext,
) -> None:
    save = make_candidate(context, "Save", time_sec=94.0)
    verdict = _relabel(_code(context, "Steal", True), actor_bbox_normalized=BOX, actor_time_sec=30)

    kept, _ = _apply(context, save, verdict)

    assert kept is not None
    assert kept.actor_bbox_normalized == BOX
    assert kept.actor_time_sec is None


def test_same_actor_verdict_backfills_a_missing_box(context: AnalysisContext) -> None:
    steal = make_candidate(context, "Steal", time_sec=94.0)
    steal.actor_bbox_normalized = None
    verdict = VerifierVerdict.model_validate(
        _verdict(1, actor_bbox_normalized=BOX, actor_time_sec=4.0)
    )

    kept, _ = _apply(context, steal, verdict)

    assert kept is not None
    assert kept.actor_bbox_normalized == BOX
    assert kept.actor_time_sec == pytest.approx(94.0)


def test_same_actor_verdict_never_overrides_a_pass1_box(context: AnalysisContext) -> None:
    pass1_box = [0.1, 0.1, 0.2, 0.2]
    steal = make_candidate(context, "Steal", time_sec=94.0, bbox=pass1_box)
    verdict = VerifierVerdict.model_validate(
        _verdict(1, actor_bbox_normalized=BOX, actor_time_sec=4.0)
    )

    kept, _ = _apply(context, steal, verdict)

    assert kept is not None
    assert kept.actor_bbox_normalized == pass1_box
    assert kept.actor_time_sec is None


def test_rejected_relabel_never_applies_the_box_of_the_rejected_target(
    context: AnalysisContext,
) -> None:
    save = make_candidate(context, "Save", time_sec=94.0)
    save.actor_bbox_normalized = None
    verdict = _relabel(
        _code(context, "Turnover", False), actor_bbox_normalized=BOX, actor_time_sec=3.0
    )

    kept, _ = _apply(context, save, verdict)

    assert kept is not None
    assert kept.definition.event_definition_id == wp.SAVE
    assert RELABEL_REJECTED_REASON in kept.review_reasons
    assert kept.actor_bbox_normalized is None
    assert kept.actor_time_sec is None


def test_without_clip_bounds_the_box_applies_at_the_event_time(context: AnalysisContext) -> None:
    save = make_candidate(context, "Save", time_sec=94.0)
    verdict = _relabel(_code(context, "Steal", True), actor_bbox_normalized=BOX, actor_time_sec=3)

    kept, _ = apply_event_verdict(save, verdict, _catalog(context), context.profile, "white")

    assert kept is not None
    assert kept.actor_bbox_normalized == BOX
    assert kept.actor_time_sec is None


def test_verifier_actor_hint_drops_the_time_without_a_valid_box() -> None:
    verdict = VerifierVerdict(
        item_id=1, verdict="keep", confidence=0.9, actor_bbox_normalized=None, actor_time_sec=2.0
    )

    assert verifier_actor_hint(verdict, CLIP_START_SEC, CLIP_END_SEC) == (None, None)


# ------------------------------------------------------------------ verifier wiring


@pytest.mark.parametrize(
    ("name", "positive", "target_name", "target_positive", "time_sec"),
    [("Save", True, "Steal", True, 144.0), ("Goal", False, "Goal", True, 300.0)],
)
def test_actor_changing_relabel_carries_the_box_through_the_verifier(
    sample_context: AnalysisContext,
    tmp_path: Path,
    name: str,
    positive: bool,
    target_name: str,
    target_positive: bool,
    time_sec: float,
) -> None:
    target = _code(sample_context, target_name, target_positive)

    def responder(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        return [
            _verdict(
                ids[0],
                verdict="relabel",
                relabel_prompt_code=target,
                actor_bbox_normalized=BOX,
                actor_time_sec=2.0,
            )
        ]

    verifier, _, _ = _verifier(responder)
    candidate = _event(sample_context, name, time_sec, positive)
    candidate.actor_bbox_normalized = [0.8, 0.1, 0.9, 0.3]

    result = _run(verifier, sample_context, [candidate], tmp_path=tmp_path)

    event = result.events[0]
    record = result.verdicts[0]
    assert event.definition.prompt_code == target
    assert event.actor_bbox_normalized == BOX
    assert event.actor_time_sec == pytest.approx(record.clip_start_sec + 2.0)
    assert record.actor_bbox_normalized == BOX
    assert record.actor_time_sec == pytest.approx(2.0)


# ------------------------------------------------------------------ goal back-tracking


def _answer(code: str | None, offset: float | None = 6.0, **extra: Any) -> GoalCauseVerdict:
    return GoalCauseVerdict(
        item_id=1, cause_prompt_code=code, cause_offset_sec=offset, confidence=0.9, **extra
    )


def test_created_cause_carries_the_answer_box_and_absolute_time(context: AnalysisContext) -> None:
    goal = _goal(context, conceded=False)
    request = _request(context, goal)
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX, actor_time_sec=5.5)

    result = apply_goal_causes([request], {1: answer}, [goal], PROFILE, "white")

    outcome = result.outcomes[0]
    created = result.created[0]
    assert outcome.status == GoalCauseStatus.CREATED
    assert outcome.actor_bbox_normalized == BOX
    assert outcome.actor_time_sec == pytest.approx(CLIP_START_SEC + 5.5)
    assert created.actor_bbox_normalized == BOX
    assert created.actor_time_sec == pytest.approx(CLIP_START_SEC + 5.5)


def test_created_cause_without_an_answer_time_localizes_the_box_at_the_cause(
    context: AnalysisContext,
) -> None:
    goal = _goal(context, conceded=False)
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE)

    assert result.created[0].actor_bbox_normalized == BOX
    assert result.created[0].actor_time_sec == pytest.approx(CLIP_START_SEC + 6.0)


@pytest.mark.parametrize("bad_box", [[0.6, 0.2, 0.4, 0.5], [0.1, 0.2, 0.3], [2.0, 2.0, 3.0, 3.0]])
def test_created_cause_discards_a_malformed_box(
    context: AnalysisContext, bad_box: list[float]
) -> None:
    goal = _goal(context, conceded=False)
    answer = _answer(
        _code(context, "Assist", True), actor_bbox_normalized=bad_box, actor_time_sec=5.0
    )

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE)

    assert result.outcomes[0].actor_bbox_normalized is None
    assert result.outcomes[0].actor_time_sec is None
    assert result.created[0].actor_bbox_normalized is None
    assert result.created[0].actor_time_sec is None


def test_created_cause_with_an_out_of_clip_time_falls_back_to_the_cause_time(
    context: AnalysisContext,
) -> None:
    goal = _goal(context, conceded=False)
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX, actor_time_sec=42.0)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE)

    assert result.created[0].actor_time_sec == pytest.approx(CLIP_START_SEC + 6.0)


def test_confirmed_cause_without_a_box_is_backfilled(context: AnalysisContext) -> None:
    goal = _goal(context, conceded=False)
    assist = make_candidate(context, "Assist", time_sec=CLIP_START_SEC + 6.5)
    assist.actor_bbox_normalized = None
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX, actor_time_sec=6)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [assist, goal], PROFILE)

    assert result.outcomes[0].status == GoalCauseStatus.CONFIRMED
    assert assist.actor_bbox_normalized == BOX
    assert assist.actor_time_sec == pytest.approx(CLIP_START_SEC + 6.0)


def test_confirmed_cause_backfill_without_an_answer_time_uses_the_cause_time(
    context: AnalysisContext,
) -> None:
    goal = _goal(context, conceded=False)
    assist = make_candidate(context, "Assist", time_sec=CLIP_START_SEC + 6.5)
    assist.actor_bbox_normalized = None
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [assist, goal], PROFILE)

    assert result.outcomes[0].status == GoalCauseStatus.CONFIRMED
    assert assist.actor_bbox_normalized == BOX
    assert assist.actor_time_sec == pytest.approx(CLIP_START_SEC + 6.0)
    assert result.outcomes[0].actor_time_sec == pytest.approx(CLIP_START_SEC + 6.0)


def test_confirmed_cause_keeps_its_own_box(context: AnalysisContext) -> None:
    goal = _goal(context, conceded=False)
    pass1_box = [0.1, 0.1, 0.2, 0.2]
    assist = make_candidate(context, "Assist", time_sec=CLIP_START_SEC + 6.5, bbox=pass1_box)
    answer = _answer(_code(context, "Assist", True), actor_bbox_normalized=BOX, actor_time_sec=6)

    apply_goal_causes([_request(context, goal)], {1: answer}, [assist, goal], PROFILE)

    assert assist.actor_bbox_normalized == pass1_box
    assert assist.actor_time_sec is None


# ------------------------------------------------------------------ Pass 2 integration


def _observations(boxes: dict[float, tuple[float, float, float, float]], label: str):
    return [
        TrackletObservation(index, time_sec, box, 0.9, label)
        for index, (time_sec, box) in enumerate(sorted(boxes.items()))
    ]


def _swapping_tracklets() -> list[Tracklet]:
    """Track 1 sits in the hint box at 18 s, track 2 at 20 s; both are tracked players."""
    first = Tracklet(1, _observations({18.0: TARGET_PX, 20.0: FAR_PX}, "White team"))
    second = Tracklet(2, _observations({18.0: FAR_PX, 20.0: TARGET_PX}, "White team"))
    return [first, second]


def _match_candidate(context: AnalysisContext, actor_time_sec: float | None):
    candidate = make_candidate(context, "Steal", time_sec=20.0, bbox=HINT)
    candidate.actor_time_sec = actor_time_sec
    return ActorMatcher().match_detailed(
        candidate, _swapping_tracklets(), context, FRAME_W, FRAME_H
    )


def test_actor_matcher_compares_the_box_at_its_actor_time(context: AnalysisContext) -> None:
    result = _match_candidate(context, 18.0)

    assert result.matched is not None
    assert result.matched.tracklet.track_id == 1
    assert result.matched.has_spatial_hint is True


@pytest.mark.parametrize("actor_time_sec", [None, 5.0, 40.0])
def test_actor_matcher_keeps_the_event_time_without_an_in_window_actor_time(
    context: AnalysisContext, actor_time_sec: float | None
) -> None:
    result = _match_candidate(context, actor_time_sec)

    assert result.matched is not None
    assert result.matched.tracklet.track_id == 2


def test_spatial_hint_time_needs_a_box(context: AnalysisContext) -> None:
    candidate = make_candidate(context, "Steal", time_sec=20.0)
    candidate.actor_bbox_normalized = None
    candidate.actor_time_sec = 18.0

    assert spatial_hint_time(candidate, None, _swapping_tracklets()) is None


def test_relabelled_steal_reaches_pass2_with_a_spatial_hint(context: AnalysisContext) -> None:
    save = make_candidate(context, "Save", time_sec=20.0, bbox=[0.8, 0.1, 0.9, 0.3])
    verdict = _relabel(_code(context, "Steal", True), actor_bbox_normalized=HINT, actor_time_sec=1)
    kept, _ = apply_event_verdict(
        save,
        verdict,
        _catalog(context),
        context.profile,
        "white",
        clip_start_sec=17.0,
        clip_end_sec=23.0,
    )
    assert kept is not None

    result = ActorMatcher().match_detailed(kept, _swapping_tracklets(), context, FRAME_W, FRAME_H)

    assert kept.actor_time_sec == pytest.approx(18.0)
    assert result.matched is not None
    assert result.matched.has_spatial_hint is True
    assert result.matched.tracklet.track_id == 1


def test_backtracked_cause_reaches_pass2_with_a_spatial_hint(context: AnalysisContext) -> None:
    goal = _goal(context, conceded=False, time_sec=21.0)
    answer = GoalCauseVerdict(
        item_id=1,
        cause_prompt_code=_code(context, "Assist", True),
        cause_offset_sec=9.0,
        confidence=0.9,
        actor_bbox_normalized=HINT,
        actor_time_sec=7.0,
    )
    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE, "white")
    created = result.created[0]

    match = ActorMatcher().match_detailed(created, _swapping_tracklets(), context, FRAME_W, FRAME_H)

    assert created.video_time_sec == pytest.approx(20.0)
    assert created.actor_time_sec == pytest.approx(18.0)
    assert match.matched is not None
    assert match.matched.has_spatial_hint is True
    assert match.matched.tracklet.track_id == 1


def _evidence(actor_time_sec: float | None) -> FrameEvidence:
    hint = EventHint(
        event_time_sec=20.0,
        pass1_confidence=0.9,
        target_bbox_normalized=(HINT[0], HINT[1], HINT[2], HINT[3]),
        is_shot=False,
        is_ball_action=False,
        is_goalkeeper_event=False,
        actor_time_sec=actor_time_sec,
    )
    times = [17.0 + 0.25 * index for index in range(15)]

    def track(track_id: int, early_box, late_box) -> TrackEvidence:
        samples = tuple(
            BoxSample(index, time_sec, early_box if time_sec <= 18.5 else late_box, 0.9)
            for index, time_sec in enumerate(times)
        )
        return TrackEvidence(track_id, samples, TeamClass.TRACKED, tracked_share=1.0)

    tracks = (track(1, TARGET_PX, FAR_PX), track(2, FAR_PX, TARGET_PX))
    return FrameEvidence(hint, FRAME_W, FRAME_H, tracks)


def test_refined_match_scores_the_box_around_its_actor_time() -> None:
    assert refine_match(_evidence(18.0)).best.track_id == 1
    assert refine_match(_evidence(None)).best.track_id == 2


def _carrier_evidence(
    target: tuple[float, float, float, float] | None, actor_time_sec: float | None
) -> FrameEvidence:
    """Tracks sampled only over 19..20.5 s; the ball sits on track 1 the whole time."""
    hint = EventHint(
        event_time_sec=20.0,
        pass1_confidence=0.9,
        target_bbox_normalized=target,
        is_shot=False,
        is_ball_action=False,
        is_goalkeeper_event=False,
        actor_time_sec=actor_time_sec,
    )
    times = [19.0 + 0.25 * index for index in range(7)]

    def samples(box: tuple[float, float, float, float]) -> tuple[BoxSample, ...]:
        return tuple(BoxSample(round(t / 0.25), t, box, 0.9) for t in times)

    tracks = (
        TrackEvidence(1, samples(TARGET_PX), TeamClass.TRACKED, tracked_share=1.0),
        TrackEvidence(2, samples(FAR_PX), TeamClass.TRACKED, tracked_share=1.0),
    )
    ball = samples((190.0, 100.0, 198.0, 108.0))
    return FrameEvidence(hint, FRAME_W, FRAME_H, tracks, ball)


def test_carrier_gets_full_weight_when_the_actor_time_falls_in_a_track_gap() -> None:
    box = (HINT[0], HINT[1], HINT[2], HINT[3])
    in_gap = refine_match(_carrier_evidence(box, 17.0))
    without_box = refine_match(_carrier_evidence(None, None))
    with_samples = refine_match(_carrier_evidence(box, 19.5))

    assert in_gap.best is not None
    assert without_box.best is not None
    assert in_gap.best.track_id == 1
    assert in_gap.best.spatial == pytest.approx(0.0)
    assert in_gap.best.score == pytest.approx(without_box.best.score)
    assert with_samples.best is not None
    assert with_samples.best.score != pytest.approx(without_box.best.score)


def test_frame_evidence_persists_the_actor_time_only_when_set() -> None:
    with_time = _evidence(18.0).to_dict()
    without_time = _evidence(None).to_dict()

    assert with_time["actorTimeSec"] == pytest.approx(18.0)
    assert "actorTimeSec" not in without_time
    assert FrameEvidence.from_dict(with_time).hint.actor_time_sec == pytest.approx(18.0)
    assert FrameEvidence.from_dict(without_time).hint.actor_time_sec is None


def test_event_hint_carries_the_actor_time(context: AnalysisContext) -> None:
    candidate = make_candidate(context, "Steal", time_sec=20.0)

    assert event_hint(candidate, PROFILE, None).actor_time_sec is None
    assert event_hint(candidate, PROFILE, None, actor_time_sec=18.0).actor_time_sec == (
        pytest.approx(18.0)
    )


# ------------------------------------------------------------------ back-tracking prompt


def test_positive_batch_renders_only_scored_goal_guidance(context: AnalysisContext) -> None:
    text = _batch_text(context, [_goal(context, conceded=False)])

    for phrase in POSITIVE_ONLY:
        assert phrase in text
    for phrase in NEGATIVE_ONLY:
        assert phrase not in text


def test_conceded_batch_renders_only_conceded_goal_guidance(context: AnalysisContext) -> None:
    text = _batch_text(context, [_goal(context, conceded=True)])

    for phrase in NEGATIVE_ONLY:
        assert phrase in text
    for phrase in POSITIVE_ONLY:
        assert phrase not in text


def test_mixed_batch_headers_keep_guidance_to_their_own_polarity(
    context: AnalysisContext,
) -> None:
    goals = [_goal(context, conceded=False, time_sec=50.0), _goal(context, conceded=True)]
    requests = build_backtrack_requests(PROFILE, context.event_catalog, goals)
    scored, conceded = (build_backtrack_clip_header(request) for request in requests)
    prompt = build_backtrack_prompt(context, requests)

    assert EXCLUSION_EARNED_CRITERIA in scored
    assert ASSIST_CRITERIA in scored
    assert EXCLUSION_CRITERIA not in scored
    assert PLAYER_BEATEN_CRITERIA not in scored
    assert EXCLUSION_CRITERIA in conceded
    assert TURNOVER_CRITERIA in conceded
    assert EXCLUSION_EARNED_CRITERIA not in conceded
    assert ASSIST_CRITERIA not in conceded
    assert SCORED_GOAL_RULE in prompt
    assert CONCEDED_GOAL_RULE in prompt


@pytest.mark.parametrize("conceded", [False, True])
def test_header_renders_the_full_eligible_list(context: AnalysisContext, conceded: bool) -> None:
    request = _request(context, _goal(context, conceded=conceded))

    header = build_backtrack_clip_header(request)

    assert request.eligible
    for definition in request.eligible:
        assert f"`{definition.prompt_code}` ({definition.name}, " in header


def test_eligible_lists_keep_every_cause_of_each_polarity(context: AnalysisContext) -> None:
    scored = _request(context, _goal(context, conceded=False))
    conceded = _request(context, _goal(context, conceded=True))
    scored_ids = {definition.event_definition_id for definition in scored.eligible}
    conceded_ids = {definition.event_definition_id for definition in conceded.eligible}

    assert {wp.ASSIST, wp.KEY_PASS, wp.STEAL, wp.EXCLUSION_EARNED, wp.PENALTY_EARNED} <= (
        scored_ids
    )
    assert {
        wp.PLAYER_BEATEN,
        wp.TURNOVER,
        wp.BAD_PASS,
        wp.BALL_UNDER,
        wp.GOALKEEPER_ERROR,
        wp.EXCLUSION,
        wp.PENALTY_COMMITTED,
        wp.RED_CARD_18S,
        wp.RED_CARD_PENALTY,
        wp.RED_CARD_4MIN,
    } <= conceded_ids


@pytest.mark.parametrize("conceded", [False, True])
def test_prompt_is_null_first_and_lists_every_null_case(
    context: AnalysisContext, conceded: bool
) -> None:
    prompt = build_backtrack_prompt(context, [_request(context, _goal(context, conceded))])

    assert "`cause_prompt_code: null` is the DEFAULT answer." in prompt
    assert "do NOT guess or force a cause" in prompt
    assert "3. Return `null` for:" in prompt
    assert len(NULL_CAUSE_CASES) == 4
    for case in NULL_CAUSE_CASES:
        assert f"   - {case}\n" in prompt
    assert "for a scored goal, a solo 1v1 drive or beat with no setup pass;" in prompt
    assert "direct free-throw shot" in prompt
    assert "rebound off the post" in prompt
    assert "no eligible tracked-team action is clearly visible" in prompt


def test_prompt_requires_the_actor_box_for_a_named_cause(context: AnalysisContext) -> None:
    prompt = build_backtrack_prompt(context, [_request(context, _goal(context, False))])

    assert "whenever `cause_prompt_code` is not null and the acting tracked player is" in prompt
    assert "you MUST return `actor_bbox_normalized`" in prompt
    assert "x1 < x2 and y1 < y2" in prompt
    assert "seconds from the START of the clip at which that player is inside the box" in prompt


def test_assist_criteria_allow_strokes_and_never_say_no_dribble(
    context: AnalysisContext,
) -> None:
    text = _batch_text(context, [_goal(context, conceded=False)])

    assert "One or two strokes or ball pumps by the receiver before shooting still count" in text
    assert "catch-and-shoot or a pass to a breakaway finish" in text
    assert "no dribble" not in text.lower()


def test_technical_exclusions_never_credit_exclusion_earned(context: AnalysisContext) -> None:
    text = _batch_text(context, [_goal(context, conceded=False)])

    assert "Technical opponent exclusions (for example throwing the ball away or delay)" in text


def test_ordinary_free_throw_is_never_an_exclusion(context: AnalysisContext) -> None:
    text = _batch_text(context, [_goal(context, conceded=True)])

    assert "An ordinary free throw is never this cause." in text


def test_prompts_never_leak_match_times_or_event_ids(context: AnalysisContext) -> None:
    goals = [_goal(context, False, LEAK_GOAL_SEC), _goal(context, True, LEAK_GOAL_SEC + 60.0)]
    backtrack = _batch_text(context, goals)
    verifier = build_verifier_prompt(
        context,
        [
            ClipDescriptor(
                item_id=1,
                is_anchor=False,
                label="`EVT_10_ASV_POS` (Save, POSITIVE)",
                period_number=1,
                candidate_offset_sec=4.0,
                clip_duration_sec=7.0,
            )
        ],
    )

    for text in (backtrack, verifier):
        assert "1383" not in text
        assert "1443" not in text
        assert "event_0" not in text
        assert "cand0" not in text
        assert "goal_cause" not in text


def test_default_profile_has_no_cause_guidance(context: AnalysisContext) -> None:
    from video_analyzer.sport import DefaultProfile

    assert DefaultProfile().goal_cause_guidance(wp.ASSIST) is None
    assert PROFILE.goal_cause_guidance(wp.KEY_PASS) is None
