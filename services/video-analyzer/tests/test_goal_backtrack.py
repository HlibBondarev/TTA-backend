"""Goal back-tracking clips (#182): parsing, confirm/create rules, stage wiring and budget."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from tests.support import find_definition, make_candidate, make_context
from tests.test_goal_stoppage import _job, _resolution, _settings
from tests.test_verifier import FakeFFmpeg, FakeModels, _verifier
from video_analyzer.gemini.resilience import GeminiJobScope, job_scope
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.pass1.goal_linker import GoalLinkOutcome, GoalLinkRules, link_goals
from video_analyzer.pass1.models import ACTING_TEAM_TRACKED, Pass1EventCandidate
from video_analyzer.pipeline.verification_stage import (
    GOAL_BACKTRACK_BUDGET_EXCEEDED,
    VerificationStage,
)
from video_analyzer.sport import AnalysisContext, DefaultProfile
from video_analyzer.sport.profile import ClipWindow, WaterPoloProfile
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.clip_budget import estimate_backtrack_budget
from video_analyzer.verifier.goal_backtrack import (
    CONFIRM_TOLERANCE_SEC,
    GoalBacktrackRequest,
    GoalBacktrackResponse,
    apply_goal_causes,
    build_backtrack_requests,
    eligible_causes,
)
from video_analyzer.verifier.goal_backtrack_prompt import (
    build_backtrack_clip_header,
    build_backtrack_prompt,
)
from video_analyzer.verifier.models import (
    GOAL_CAUSE_BACKTRACKED_REASON,
    GoalCauseBatchResponse,
    GoalCauseStatus,
    GoalCauseVerdict,
    VerificationResult,
)

PROFILE = WaterPoloProfile()
GOAL_SEC = 100.0
CLIP_START_SEC = GOAL_SEC - 10.0


@pytest.fixture
def context() -> AnalysisContext:
    return make_context()


def _goal(context: AnalysisContext, conceded: bool = True, time_sec: float = GOAL_SEC):
    return make_candidate(context, "Goal", is_positive=not conceded, time_sec=time_sec)


def _code(context: AnalysisContext, name: str, positive: bool) -> str:
    return find_definition(context, name, positive).prompt_code


def _answer(item_id: int = 1, code: str | None = None, offset: float | None = 6.0, **extra: Any):
    return GoalCauseVerdict(
        item_id=item_id,
        cause_prompt_code=code,
        cause_offset_sec=offset,
        **{"confidence": 0.9, **extra},
    )


def _request(context: AnalysisContext, goal: Pass1EventCandidate) -> GoalBacktrackRequest:
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [goal])
    assert len(requests) == 1
    return requests[0]


# ------------------------------------------------------------------ requests


def test_profile_window_covers_ten_seconds_before_and_one_after_the_goal() -> None:
    assert PROFILE.goal_backtrack_window == ClipWindow(10.0, 1.0)
    assert DefaultProfile().goal_backtrack_window is None


def test_conceded_goal_gets_only_negative_lead_to_goal_causes(context: AnalysisContext) -> None:
    eligible = eligible_causes(PROFILE, context.event_catalog, _goal(context).definition)

    ids = {definition.event_definition_id for definition in eligible}
    assert ids
    assert all(not definition.is_positive for definition in eligible)
    assert ids <= set(PROFILE.lead_to_goal_windows)
    assert find_definition(context, "Player Beaten", False).event_definition_id in ids
    assert find_definition(context, "Exclusion", False).event_definition_id in ids


def test_scored_goal_gets_only_positive_causes_and_never_a_goal(context: AnalysisContext) -> None:
    eligible = eligible_causes(PROFILE, context.event_catalog, _goal(context, False).definition)

    assert all(definition.is_positive for definition in eligible)
    assert not {d.event_definition_id for d in eligible} & PROFILE.goal_event_ids
    assert find_definition(context, "Penalty Earned").event_definition_id in {
        d.event_definition_id for d in eligible
    }


def test_one_request_per_goal_in_time_order(context: AnalysisContext) -> None:
    late, early = _goal(context, time_sec=300.0), _goal(context, False, time_sec=50.0)
    steal = make_candidate(context, "Steal", time_sec=40.0)

    requests = build_backtrack_requests(PROFILE, context.event_catalog, [late, steal, early])

    assert [r.goal for r in requests] == [early, late]
    assert [r.item_id for r in requests] == [1, 2]
    assert requests[0].clip_start_sec == 40.0
    assert requests[0].clip_end_sec == 51.0


def test_clip_start_is_clamped_at_the_video_start(context: AnalysisContext) -> None:
    assert _request(context, _goal(context, time_sec=4.0)).clip_start_sec == 0.0


def test_default_profile_asks_nothing(context: AnalysisContext) -> None:
    assert build_backtrack_requests(DefaultProfile(), context.event_catalog, [_goal(context)]) == []


# ------------------------------------------------------------------ parsing


def test_answer_rejects_a_negative_offset_and_out_of_range_confidence() -> None:
    with pytest.raises(ValueError):
        GoalCauseVerdict(item_id=1, cause_offset_sec=-0.1, confidence=0.9)
    with pytest.raises(ValueError):
        GoalCauseVerdict(item_id=1, confidence=1.2)


def test_batch_response_parses_null_cause() -> None:
    payload = {"verdicts": [{"item_id": 3, "cause_prompt_code": None, "confidence": 0.7}]}

    parsed = GoalCauseBatchResponse.model_validate(payload)

    assert parsed.verdicts[0].cause_prompt_code is None
    assert parsed.verdicts[0].cause_offset_sec is None


# ------------------------------------------------------------------ apply rules


def test_answer_creates_a_tracked_candidate_flagged_for_review(context: AnalysisContext) -> None:
    goal = _goal(context)
    request = _request(context, goal)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [request], {1: _answer(code=code, reason="beaten 1v1")}, [goal], PROFILE, "white"
    )

    assert len(result.created) == 1
    cause = result.created[0]
    assert result.events == [cause, goal]
    assert cause.video_time_sec == CLIP_START_SEC + 6.0
    assert cause.definition.prompt_code == code
    assert cause.acting_team == ACTING_TEAM_TRACKED
    assert cause.needs_review is True
    assert cause.review_reasons == [GOAL_CAUSE_BACKTRACKED_REASON]
    assert cause.actor_bbox_normalized is None
    assert cause.cap_color_hint == "white"
    assert cause.period_number == goal.period_number
    assert "beaten 1v1" in (cause.evidence or "")
    assert result.outcomes[0].status == GoalCauseStatus.CREATED
    assert result.outcomes[0].cause_object_id == id(cause)


def test_created_cause_is_inserted_before_the_first_later_event(context: AnalysisContext) -> None:
    early = make_candidate(context, "Turnover", False, time_sec=91.0)
    late = make_candidate(context, "Turnover", False, time_sec=97.0)
    goal = _goal(context)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [_request(context, goal)], {1: _answer(code=code)}, [early, late, goal], PROFILE
    )

    assert result.events == [early, result.created[0], late, goal]


@pytest.mark.parametrize(
    ("existing_sec", "status"),
    [
        (CLIP_START_SEC + 6.0 + CONFIRM_TOLERANCE_SEC, GoalCauseStatus.CONFIRMED),
        (CLIP_START_SEC + 6.0 - CONFIRM_TOLERANCE_SEC, GoalCauseStatus.CONFIRMED),
        (CLIP_START_SEC + 6.0 + CONFIRM_TOLERANCE_SEC + 0.001, GoalCauseStatus.CREATED),
    ],
)
def test_existing_candidate_within_the_tolerance_is_confirmed(
    context: AnalysisContext, existing_sec: float, status: GoalCauseStatus
) -> None:
    existing = make_candidate(context, "Player Beaten", False, time_sec=existing_sec)
    goal = _goal(context)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [_request(context, goal)], {1: _answer(code=code)}, [existing, goal], PROFILE
    )

    assert result.outcomes[0].status == status
    if status == GoalCauseStatus.CONFIRMED:
        assert result.created == []
        assert result.events == [existing, goal]
        assert result.outcomes[0].cause_object_id == id(existing)
        assert existing.review_reasons == []


def test_existing_candidate_with_another_label_is_not_confirmed(context: AnalysisContext) -> None:
    other = make_candidate(context, "Turnover", False, time_sec=CLIP_START_SEC + 6.0)
    goal = _goal(context)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [_request(context, goal)], {1: _answer(code=code)}, [other, goal], PROFILE
    )

    assert result.outcomes[0].status == GoalCauseStatus.CREATED


@pytest.mark.parametrize(("offset", "accepted"), [(4.0, False), (5.0, False), (5.001, True)])
def test_second_goal_cause_must_follow_the_previous_goal(
    context: AnalysisContext, offset: float, accepted: bool
) -> None:
    first, second = _goal(context, time_sec=100.0), _goal(context, time_sec=105.0)
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [first, second])
    code = _code(context, "Exclusion", False)
    # The first goal's cause sits at 95.0 s; the second goal's clip starts at 95.0 s.
    answers = {1: _answer(1, code, offset=5.0), 2: _answer(2, code, offset=offset)}

    result = apply_goal_causes(requests, answers, [first, second], PROFILE)

    assert result.outcomes[0].status == GoalCauseStatus.CREATED
    expected = GoalCauseStatus.CREATED if accepted else GoalCauseStatus.REJECTED
    assert result.outcomes[1].status == expected
    assert len(result.created) == (2 if accepted else 1)


@pytest.mark.parametrize(
    ("name", "positive", "offset", "detail"),
    [
        ("Steal", True, 6.0, "is not an eligible cause"),
        ("Goal", False, 6.0, "is not an eligible cause"),
        ("Player Beaten", False, 10.0, "is not before the goal"),
        ("Player Beaten", False, 10.5, "is not before the goal"),
        ("Player Beaten", False, None, "has no time"),
    ],
)
def test_invalid_answers_are_rejected_with_a_warning(
    context: AnalysisContext, name: str, positive: bool, offset: float | None, detail: str
) -> None:
    goal = _goal(context)
    answer = _answer(code=_code(context, name, positive), offset=offset)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE)

    assert result.events == [goal]
    assert result.outcomes[0].status == GoalCauseStatus.REJECTED
    assert detail in (result.outcomes[0].detail or "")
    assert detail in result.warnings[0]


def test_unknown_code_is_rejected(context: AnalysisContext) -> None:
    goal = _goal(context)

    result = apply_goal_causes(
        [_request(context, goal)], {1: _answer(code="EVT_999_NOPE")}, [goal], PROFILE
    )

    assert result.outcomes[0].status == GoalCauseStatus.REJECTED


def test_cause_just_before_the_goal_is_accepted(context: AnalysisContext) -> None:
    goal = _goal(context)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [_request(context, goal)], {1: _answer(code=code, offset=9.999)}, [goal], PROFILE
    )

    assert result.created[0].video_time_sec == 99.999


@pytest.mark.parametrize(("confidence", "created"), [(0.6, True), (0.59, False)])
def test_low_confidence_answers_change_nothing(
    context: AnalysisContext, confidence: float, created: bool
) -> None:
    goal = _goal(context)
    answer = _answer(code=_code(context, "Player Beaten", False), confidence=confidence)

    result = apply_goal_causes([_request(context, goal)], {1: answer}, [goal], PROFILE)

    assert bool(result.created) is created
    expected = GoalCauseStatus.CREATED if created else GoalCauseStatus.LOW_CONFIDENCE
    assert result.outcomes[0].status == expected


def test_no_cause_and_missing_answers_change_nothing(context: AnalysisContext) -> None:
    first, second = _goal(context, time_sec=100.0), _goal(context, time_sec=200.0)
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [first, second])

    result = apply_goal_causes(requests, {1: _answer(code=None)}, [first, second], PROFILE)

    assert result.events == [first, second]
    assert [o.status for o in result.outcomes] == [
        GoalCauseStatus.NO_CAUSE,
        GoalCauseStatus.MISSING,
    ]
    assert result.warnings == []


# -------------------------------------------------------------- stage + linker (mocked verifier)


class _BacktrackingVerifier(BaseEventVerifier):
    """Keeps every candidate and answers each back-tracking clip from ``answers``."""

    def __init__(self, answers: dict[int, GoalCauseVerdict], fail: bool = False) -> None:
        self.answers = answers
        self.requests: list[GoalBacktrackRequest] = []
        self._fail = fail

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        return VerificationResult(events=list(events), anchors=list(anchors))

    def backtrack_goals(self, context, requests, mezzanine_path, work_dir, cancel_event=None):
        self.requests.extend(requests)
        if self._fail:
            raise RuntimeError("backtracking exploded")
        return GoalBacktrackResponse(verdicts=dict(self.answers), warnings=["batch note"])


def test_backtracked_cause_is_consumed_by_the_goal_linker(
    context: AnalysisContext, tmp_path: Path
) -> None:
    goal = _goal(context)
    code = _code(context, "Player Beaten", False)
    verifier = _BacktrackingVerifier({1: _answer(code=code, offset=7.0)})

    result = VerificationStage(verifier, _settings()).run(_job([goal], [], tmp_path), _resolution())
    links = link_goals(result.events, [], GoalLinkRules.for_profile(PROFILE))

    assert [r.goal for r in verifier.requests] == [goal]
    cause = result.goal_cause_candidates[0]
    assert result.events == [cause, goal]
    decision = links.decisions[0]
    assert decision.outcome == GoalLinkOutcome.LINKED
    assert result.events[decision.cause_index or 0] is cause
    assert decision.active_sec == 3.0
    assert result.goal_causes[0].status == GoalCauseStatus.CREATED
    assert "batch note" in result.warnings


def test_stage_without_goals_never_calls_backtracking(
    context: AnalysisContext, tmp_path: Path
) -> None:
    verifier = _BacktrackingVerifier({})
    steal = make_candidate(context, "Steal", time_sec=10.0)

    result = VerificationStage(verifier, _settings()).run(
        _job([steal], [], tmp_path), _resolution()
    )

    assert verifier.requests == []
    assert result.goal_causes == []


def test_backtracking_failure_fails_open(context: AnalysisContext, tmp_path: Path) -> None:
    goal = _goal(context)
    verifier = _BacktrackingVerifier({}, fail=True)

    result = VerificationStage(verifier, _settings()).run(_job([goal], [], tmp_path), _resolution())

    assert result.events == [goal]
    assert any(w.startswith("Goal back-tracking failed open:") for w in result.warnings)


def test_backtracking_cancellation_propagates(context: AnalysisContext, tmp_path: Path) -> None:
    class _Cancelled(_BacktrackingVerifier):
        def backtrack_goals(self, *args: Any, **kwargs: Any) -> GoalBacktrackResponse:
            raise FFmpegCancelledError("cancelled")

    stage = VerificationStage(_Cancelled({}), _settings())
    job = _job([_goal(context)], [], tmp_path)
    resolution = _resolution()

    with pytest.raises(FFmpegCancelledError):
        stage.run(job, resolution)


# ------------------------------------------------------------------ budget


def test_backtracking_cost_is_logged_and_fits_a_twelve_goal_match(
    context: AnalysisContext, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    goals = [_goal(context, time_sec=100.0 + 150.0 * n) for n in range(12)]
    settings = _settings()

    with caplog.at_level(logging.INFO, logger="video_analyzer.pipeline.verification_stage"):
        stage = VerificationStage(_BacktrackingVerifier({}), settings)
        estimate = stage.estimate_clip_budget(_job(goals, [], tmp_path))
        stage.run(_job(goals, [], tmp_path), _resolution())

    assert estimate.backtrack is not None
    assert estimate.backtrack.clip_count == 12
    assert estimate.backtrack.clip_sec == 12 * 11.0
    assert estimate.backtrack.call_count == 3
    assert estimate.backtrack.cost_usd is not None
    assert estimate.backtrack.cost_usd < 0.2
    assert estimate.total_cost_usd is not None
    assert estimate.cost_usd is not None
    assert estimate.total_cost_usd > estimate.cost_usd
    messages = [record.getMessage() for record in caplog.records]
    assert any(m.startswith("Goal back-tracking budget: 12 goal") for m in messages)
    assert any("Plus 12 goal back-tracking clip(s)" in m for m in messages)


def test_estimate_without_goals_has_no_backtracking(tmp_path: Path) -> None:
    estimate = VerificationStage(_BacktrackingVerifier({}), _settings()).estimate_clip_budget(
        _job([], [], tmp_path)
    )

    assert estimate.backtrack is None
    assert estimate.total_cost_usd == estimate.cost_usd


def test_backtracking_over_the_remaining_budget_is_skipped(
    context: AnalysisContext, tmp_path: Path
) -> None:
    verifier = _BacktrackingVerifier({})
    goal = _goal(context)

    with job_scope(GeminiJobScope(max_calls=None, max_cost_usd=0.000001)):
        result = VerificationStage(verifier, _settings()).run(
            _job([goal], [], tmp_path), _resolution()
        )

    assert verifier.requests == []
    assert any(w.startswith(f"{GOAL_BACKTRACK_BUDGET_EXCEEDED}:") for w in result.warnings)


def test_backtrack_estimate_is_none_when_disabled() -> None:
    settings = _settings()
    estimate = estimate_backtrack_budget(
        DefaultProfile(),
        3,
        batch_size=4,
        model_name=settings.gemini_verifier_model,
        pricing_table=settings.resolved_gemini_model_pricing,
    )

    assert estimate is None


# ------------------------------------------------------------------ Gemini verifier + prompt


def test_prompt_header_lists_the_goal_and_its_eligible_causes(context: AnalysisContext) -> None:
    request = _request(context, _goal(context))

    header = build_backtrack_clip_header(request)
    prompt = build_backtrack_prompt(context, [request])

    assert header.startswith("Clip 1 (11.0s long): a verified goal `")
    assert "happens 10.0s into this clip. Eligible causes: " in header
    assert f"`{_code(context, 'Player Beaten', False)}` (Player Beaten, NEGATIVE)" in header
    assert "Find the single TRACKED-TEAM action that caused that goal, if there is one." in prompt
    assert "`cause_offset_sec`: seconds from the START of the clip" in prompt
    assert "Never name a code outside the clip's eligible list" in prompt


def _backtrack_responder(code: str):
    def respond(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        answers = [
            {
                "item_id": item_id,
                "cause_prompt_code": code,
                "cause_offset_sec": 5.0,
                "confidence": 0.8,
            }
            for item_id in ids
        ]
        return [*answers, {"item_id": 99, "cause_prompt_code": code, "confidence": 0.9}]

    return respond


def test_gemini_verifier_cuts_one_clip_per_goal_and_parses_answers(
    context: AnalysisContext, tmp_path: Path
) -> None:
    code = _code(context, "Player Beaten", False)
    verifier, models, ffmpeg = _verifier(_backtrack_responder(code), batch_size=2)
    goals = [_goal(context, time_sec=100.0 + 50.0 * n) for n in range(3)]
    requests = build_backtrack_requests(PROFILE, context.event_catalog, goals)

    response = verifier.backtrack_goals(context, requests, tmp_path / "m.mp4", tmp_path)

    assert sorted(call["center"] for call in ffmpeg.calls) == [100.0, 150.0, 200.0]
    assert {(call["pre"], call["post"]) for call in ffmpeg.calls} == {(10.0, 1.0)}
    assert len(models.requests) == 2
    assert sorted(response.verdicts) == [1, 2, 3]
    assert response.verdicts[1].cause_prompt_code == code
    assert len(response.usages) == 2


def test_gemini_verifier_backtracking_fails_open_on_malformed_output(
    context: AnalysisContext, tmp_path: Path
) -> None:
    class _Broken(FakeModels):
        def generate_content(self, model, contents, config):
            response = super().generate_content(model, contents, config)
            response.text = json.dumps({"answers": [{"item_id": 1, "confidence": 0.9}]})
            return response

    verifier, _, _ = _verifier()
    verifier._client.models = _Broken(lambda ids, contents: [])  # type: ignore[union-attr]
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [_goal(context)])

    response = verifier.backtrack_goals(context, requests, tmp_path / "m.mp4", tmp_path)

    assert response.verdicts == {}
    assert any("failed open" in warning for warning in response.warnings)


def test_gemini_verifier_skips_goals_whose_clip_cannot_be_cut(
    context: AnalysisContext, tmp_path: Path
) -> None:
    code = _code(context, "Player Beaten", False)
    verifier, models, _ = _verifier(_backtrack_responder(code), ffmpeg=FakeFFmpeg((100.0,)))
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [_goal(context)])

    response = verifier.backtrack_goals(context, requests, tmp_path / "m.mp4", tmp_path)

    assert models.requests == []
    assert response.verdicts == {}
    assert any("could not cut goal_cause 1" in warning for warning in response.warnings)


def test_backtracking_schema_never_asks_for_is_lead_to_goal() -> None:
    from google.genai import types

    from video_analyzer.verifier.goal_backtrack_prompt import build_backtrack_response_schema

    schema = build_backtrack_response_schema(types)
    answer = schema.properties["verdicts"].items

    assert set(answer.properties) == {
        "item_id",
        "cause_prompt_code",
        "cause_offset_sec",
        "confidence",
        "reason",
        "actor_bbox_normalized",
        "actor_time_sec",
    }
    assert answer.required == ["item_id", "confidence", "actor_bbox_normalized", "actor_time_sec"]


# ------------------------------------------------------------------ review follow-ups (PR #198)


def test_requests_carry_the_previous_goal_of_the_same_period(context: AnalysisContext) -> None:
    first, second = _goal(context, time_sec=91.0), _goal(context, time_sec=100.0)
    other_period = _goal(context, time_sec=95.0)
    other_period.period_number = 2

    requests = build_backtrack_requests(
        PROFILE, context.event_catalog, [second, other_period, first]
    )

    by_goal = {id(request.goal): request.previous_goal_sec for request in requests}
    assert by_goal[id(first)] is None
    assert by_goal[id(other_period)] is None
    assert by_goal[id(second)] == 91.0


@pytest.mark.parametrize(
    ("existing_sec", "status"),
    [
        (90.0, GoalCauseStatus.CREATED),  # before the previous goal: the linker cannot use it
        (91.0, GoalCauseStatus.CREATED),  # at the previous goal: still excluded
        (91.5, GoalCauseStatus.CONFIRMED),  # after the previous goal, within the tolerance
    ],
)
def test_only_candidates_after_the_previous_goal_are_confirmed(
    context: AnalysisContext, existing_sec: float, status: GoalCauseStatus
) -> None:
    first, second = _goal(context, time_sec=91.0), _goal(context, time_sec=100.0)
    existing = make_candidate(context, "Player Beaten", False, time_sec=existing_sec)
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [first, second])
    code = _code(context, "Player Beaten", False)
    # Answer for the second goal at 92.0 s (clip starts at 90.0 s).
    answers = {2: _answer(2, code, offset=2.0)}

    result = apply_goal_causes(requests, answers, [existing, first, second], PROFILE)

    assert result.outcomes[1].status == status


def test_created_cause_after_the_previous_goal_is_linked(context: AnalysisContext) -> None:
    first, second = _goal(context, time_sec=91.0), _goal(context, time_sec=100.0)
    stale = make_candidate(context, "Player Beaten", False, time_sec=90.0)
    requests = build_backtrack_requests(PROFILE, context.event_catalog, [first, second])
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        requests, {2: _answer(2, code, offset=2.0)}, [stale, first, second], PROFILE
    )
    links = link_goals(result.events, [], GoalLinkRules.for_profile(PROFILE))

    cause = result.created[0]
    decision = next(d for d in links.decisions if result.events[d.goal_index] is second)
    assert decision.outcome == GoalLinkOutcome.LINKED
    assert result.events[decision.cause_index or 0] is cause


def _partial_payload(code: str) -> dict[str, Any]:
    return {
        "verdicts": [
            {"item_id": 1, "cause_prompt_code": code, "cause_offset_sec": 5.0, "confidence": 0.8},
            {"item_id": 2, "cause_prompt_code": code, "confidence": 1.1},
            {"item_id": 3, "cause_offset_sec": -1.0, "confidence": 0.5},
            "not an object",
        ]
    }


@pytest.mark.parametrize("path", ["parsed_dict", "json_text"])
def test_invalid_answers_are_dropped_one_by_one(
    context: AnalysisContext, caplog: pytest.LogCaptureFixture, path: str
) -> None:
    from types import SimpleNamespace

    from video_analyzer.verifier.gemini_verifier import GeminiClipVerifier

    payload = _partial_payload(_code(context, "Player Beaten", False))
    response = (
        SimpleNamespace(parsed=payload, text=None)
        if path == "parsed_dict"
        else SimpleNamespace(parsed=None, text=json.dumps(payload))
    )

    with caplog.at_level(logging.WARNING, logger="video_analyzer.verifier.gemini_verifier"):
        answers = GeminiClipVerifier._parse_backtrack_response(response)

    assert sorted(answers) == [1]
    assert answers[1].cause_offset_sec == 5.0
    rejected = [r for r in caplog.records if "Ignored invalid goal back-tracking" in r.message]
    assert len(rejected) == 3


@pytest.mark.parametrize(
    "text", ["", "{not json", "[1, 2]", json.dumps({"answers": []}), json.dumps({"verdicts": 1})]
)
def test_unreadable_envelope_still_raises_for_a_retry(text: str) -> None:
    from types import SimpleNamespace

    from video_analyzer.verifier.gemini_verifier import GeminiClipVerifier

    response = SimpleNamespace(parsed=None, text=text)

    with pytest.raises(RuntimeError):
        GeminiClipVerifier._parse_backtrack_response(response)


def test_partial_answers_survive_the_gemini_batch(context: AnalysisContext, tmp_path: Path) -> None:
    code = _code(context, "Player Beaten", False)

    def respond(ids: list[int], contents: list[Any]) -> list[Any]:
        return [
            {
                "item_id": ids[0],
                "cause_prompt_code": code,
                "cause_offset_sec": 4.0,
                "confidence": 0.9,
            },
            {"item_id": ids[1], "cause_prompt_code": code, "confidence": 7.0},
        ]

    verifier, models, _ = _verifier(respond, batch_size=2)
    goals = [_goal(context, time_sec=100.0), _goal(context, time_sec=200.0)]
    requests = build_backtrack_requests(PROFILE, context.event_catalog, goals)

    response = verifier.backtrack_goals(context, requests, tmp_path / "m.mp4", tmp_path)

    assert sorted(response.verdicts) == [1]
    assert len(models.requests) == 1
    assert not any("failed open" in warning for warning in response.warnings)


def test_candidate_from_another_period_is_not_confirmed(context: AnalysisContext) -> None:
    goal = _goal(context)
    goal.period_number = 2
    earlier_period = make_candidate(context, "Player Beaten", False, time_sec=98.5)
    code = _code(context, "Player Beaten", False)

    result = apply_goal_causes(
        [_request(context, goal)],
        {1: _answer(code=code, offset=9.0)},
        [earlier_period, goal],
        PROFILE,
    )

    assert result.outcomes[0].status == GoalCauseStatus.CREATED
    assert result.created[0].period_number == 2
    assert result.created[0] is not earlier_period
