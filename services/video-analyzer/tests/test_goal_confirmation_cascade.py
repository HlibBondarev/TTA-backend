"""Goal confirmation by post-goal cues, the rejected-goal cascade and release time (#212)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from google.genai import types as genai_types
from pydantic import ValidationError

from tests.support import make_candidate, make_context
from tests.test_goal_stoppage import _job, _resolution, _settings
from tests.test_verifier import FakeFFmpeg, FakeModels, _verdict, _verifier
from video_analyzer.debug import load_replay_bundle
from video_analyzer.debug.models import VerdictArtifactRecord
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.dead_time_filter import (
    DEFAULT_POST_GOAL_GRACE_SEC,
    filter_dead_time_events,
)
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.pipeline.verification_stage import VerificationStage
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext, DefaultProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import (
    GoalCue,
    GoalStoppageRules,
    StoppageReason,
    WaterPoloProfile,
    goal_cues_confirm_goal,
)
from video_analyzer.verifier import GeminiClipVerifier
from video_analyzer.verifier.apply import apply_event_verdict
from video_analyzer.verifier.base import GoalBacktrackResponse
from video_analyzer.verifier.goal_backtrack import GoalBacktrackRequest
from video_analyzer.verifier.goal_stoppage import (
    cascade_rejected_goal_stoppages,
    cross_check_goal_stoppages,
    is_rejected_goal,
    stoppage_judgement,
)
from video_analyzer.verifier.models import (
    GOAL_CONFIRMATION_CUES_MISSING,
    REJECTED_GOAL_STOPPAGE_DROPPED,
    RELABEL_REJECTED_REASON,
    VerdictKind,
    VerdictRecord,
    VerdictStatus,
    VerifierVerdict,
)
from video_analyzer.verifier.prompt import build_verifier_prompt, build_verifier_response_schema

PROFILE = WaterPoloProfile()
START = TimeAnchorType.STOPPAGE_START
END = TimeAnchorType.STOPPAGE_END
_BBOX = [0.4, 0.4, 0.6, 0.6]
# A match timestamp such as 709.8s, 1085s or 1318 s must never reach a prompt.
_MATCH_TIMESTAMP = re.compile(r"\b\d{3,}(\.\d+)?\s?s\b")
_MATCH_EVENT_ID = re.compile(r"\bevent_\d+\b")
_GOAL_SEC = 100.0


def _rules() -> GoalStoppageRules:
    rules = PROFILE.goal_stoppage_rules
    assert rules is not None
    return rules


def _definition(context: AnalysisContext, definition_id: EventDefinitionId) -> EventDefinition:
    return next(d for d in context.event_catalog if d.event_definition_id == definition_id)


def _code(context: AnalysisContext, definition_id: EventDefinitionId) -> str:
    return _definition(context, definition_id).prompt_code


def _catalog(context: AnalysisContext) -> dict[str, EventDefinition]:
    return {definition.prompt_code: definition for definition in context.event_catalog}


def _candidate(
    context: AnalysisContext, definition_id: EventDefinitionId, time_sec: float = _GOAL_SEC
) -> Pass1EventCandidate:
    return Pass1EventCandidate(
        video_time_sec=time_sec,
        definition=_definition(context, definition_id),
        period_number=1,
        actor_bbox_normalized=list(_BBOX),
        pool_zone_hint=None,
        cap_color_hint="white",
        confidence=0.8,
    )


def _verdict_model(**overrides: Any) -> VerifierVerdict:
    values: dict[str, Any] = {
        "item_id": 1,
        "verdict": VerdictKind.KEEP,
        "acting_team": "tracked",
        "confidence": 0.9,
    }
    values.update(overrides)
    return VerifierVerdict.model_validate(values)


def _anchor(
    time_sec: float, anchor_type: TimeAnchorType, reason: StoppageReason | None = None
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=1,
        type=anchor_type,
        confidence=0.9,
        stoppage_reason=reason,
    )


# ------------------------------------------------------------------ one-way relabels


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (wp.GOAL, wp.SHOT_ON_GOAL),
        (wp.GOAL, wp.MISSED_SHOT),
        (wp.GOAL, wp.SHOT_BLOCKED),
        (wp.GOAL, wp.PENALTY_MISSED),
        (wp.GOAL_CONCEDED, wp.SAVE),
        (wp.GOAL, wp.GOAL_CONCEDED),
        (wp.GOAL_CONCEDED, wp.GOAL),
        (wp.SHOT_ON_GOAL, wp.MISSED_SHOT),
        (wp.MISSED_SHOT, wp.SHOT_ON_GOAL),
        (wp.SHOT_BLOCKED, wp.SHOT_ON_GOAL),
        (wp.SHOT_ON_GOAL, wp.SHOT_BLOCKED),
        (wp.SHOT_BLOCKED, wp.MISSED_SHOT),
        (wp.MISSED_SHOT, wp.SHOT_BLOCKED),
    ],
)
def test_can_relabel_allows_confusable_and_one_way_targets(
    source: EventDefinitionId, target: EventDefinitionId
) -> None:
    assert PROFILE.can_relabel(source, target) is True


@pytest.mark.parametrize(
    ("source", "target"),
    [
        (wp.SHOT_ON_GOAL, wp.GOAL_CONCEDED),
        (wp.SHOT_ON_GOAL, wp.GOAL),
        (wp.MISSED_SHOT, wp.GOAL),
        (wp.SHOT_BLOCKED, wp.GOAL),
        (wp.PENALTY_MISSED, wp.GOAL),
        (wp.GOAL_CONCEDED, wp.PENALTY_MISSED),
        (wp.SHOT_BLOCKED, wp.FIELD_BLOCK),
        (wp.GOAL_CONCEDED, wp.SHOT_BLOCKED),
        (wp.SAVE, wp.GOAL_CONCEDED),
        (wp.GOAL_CONCEDED, wp.SHOT_ON_GOAL),
        (wp.GOAL_CONCEDED, wp.MISSED_SHOT),
        (wp.GOAL, wp.SAVE),
        (wp.GOAL, wp.GOAL),
    ],
)
def test_can_relabel_never_allows_reverse_or_cross_polarity_targets(
    source: EventDefinitionId, target: EventDefinitionId
) -> None:
    assert PROFILE.can_relabel(source, target) is False


def test_one_way_relabels_leave_the_symmetric_confusable_check_unchanged() -> None:
    assert PROFILE.are_confusable(wp.GOAL, wp.SHOT_ON_GOAL) is False
    assert PROFILE.are_confusable(wp.GOAL_CONCEDED, wp.SAVE) is False
    assert PROFILE.are_confusable(wp.GOAL, wp.GOAL_CONCEDED) is True


def test_neutral_profile_has_no_one_way_relabels() -> None:
    profile = DefaultProfile()

    assert profile.verifier_one_way_relabels == {}
    assert profile.can_relabel(wp.GOAL, wp.SHOT_ON_GOAL) is False


def test_goal_to_shot_relabels_keep_the_same_actor() -> None:
    assert PROFILE.relabel_changes_actor(wp.GOAL, wp.SHOT_ON_GOAL) is False
    assert PROFILE.relabel_changes_actor(wp.GOAL, wp.MISSED_SHOT) is False
    assert PROFILE.relabel_changes_actor(wp.GOAL, wp.SHOT_BLOCKED) is False
    assert PROFILE.relabel_changes_actor(wp.GOAL, wp.PENALTY_MISSED) is False


# ------------------------------------------------------------------ cue rule


@pytest.mark.parametrize(
    "cues",
    [
        [GoalCue.BALL_IN_NET],
        [GoalCue.REFEREE_GOAL_SIGNAL],
        [GoalCue.GK_RETRIEVES_TO_CENTRE, GoalCue.TEAMS_RETURN_TO_HALVES],
        [GoalCue.BALL_IN_NET, GoalCue.PERIOD_END],
        [GoalCue.GK_RETRIEVES_TO_CENTRE, GoalCue.PERIOD_END],
        [GoalCue.TEAMS_RETURN_TO_HALVES, GoalCue.PERIOD_END],
    ],
)
def test_goal_cues_confirm_the_goal(cues: list[GoalCue]) -> None:
    assert goal_cues_confirm_goal(cues) is True


@pytest.mark.parametrize(
    "cues",
    [
        [],
        [GoalCue.PERIOD_END],
        [GoalCue.GK_RETRIEVES_TO_CENTRE],
        [GoalCue.TEAMS_RETURN_TO_HALVES, GoalCue.TEAMS_RETURN_TO_HALVES],
        [GoalCue.PLAY_CONTINUES],
        [GoalCue.BALL_IN_NET, GoalCue.PLAY_CONTINUES],
        [GoalCue.REFEREE_GOAL_SIGNAL, GoalCue.BALL_IN_NET, GoalCue.PLAY_CONTINUES],
        [GoalCue.GK_RETRIEVES_TO_CENTRE, GoalCue.PERIOD_END, GoalCue.PLAY_CONTINUES],
    ],
)
def test_goal_cues_do_not_confirm_the_goal(cues: list[GoalCue]) -> None:
    assert goal_cues_confirm_goal(cues) is False


# ------------------------------------------------------------------ enum, schema and parser


def test_goal_cue_enum_has_the_documented_values() -> None:
    assert [cue.value for cue in GoalCue] == [
        "BALL_IN_NET",
        "REFEREE_GOAL_SIGNAL",
        "GK_RETRIEVES_TO_CENTRE",
        "TEAMS_RETURN_TO_HALVES",
        "PERIOD_END",
        "PLAY_CONTINUES",
    ]


def test_verifier_schema_requires_a_nullable_goal_cue_array() -> None:
    verdict = build_verifier_response_schema(genai_types).properties["verdicts"].items

    cues = verdict.model_dump(exclude_none=True)["properties"]["goal_cues"]

    assert cues["type"] == genai_types.Type.ARRAY
    assert cues["nullable"] is True
    assert cues["items"]["enum"] == [cue.value for cue in GoalCue]
    assert cues["items"]["type"] == genai_types.Type.STRING
    assert "goal_cues" in verdict.required


def test_verifier_parser_accepts_a_goal_cue_array() -> None:
    verdict = _verdict_model(goal_cues=["BALL_IN_NET", "PERIOD_END"])

    assert verdict.goal_cues == [GoalCue.BALL_IN_NET, GoalCue.PERIOD_END]


@pytest.mark.parametrize("payload", [{"goal_cues": None}, {}])
def test_verifier_parser_accepts_null_and_missing_goal_cues(payload: dict[str, Any]) -> None:
    assert _verdict_model(**payload).goal_cues is None


def test_verifier_parser_rejects_an_unknown_goal_cue() -> None:
    values = {
        "item_id": 1,
        "verdict": "keep",
        "acting_team": "tracked",
        "confidence": 0.9,
        "goal_cues": ["CROWD_CHEERS"],
    }

    with pytest.raises(ValidationError):
        VerifierVerdict.model_validate(values)


def test_pre_212_verdict_artifacts_load_without_goal_cues() -> None:
    record = VerdictArtifactRecord.model_validate(
        {
            "itemId": 1,
            "itemKind": "event",
            "videoTimeSec": 1.0,
            "periodNumber": 1,
            "label": "EVT",
            "clipStartSec": 0.0,
            "clipEndSec": 15.0,
            "fps": 4,
            "status": "verdict",
            "survived": True,
        }
    )

    assert record.goal_cues is None


def test_verdict_artifacts_round_trip_goal_cues() -> None:
    record = VerdictArtifactRecord(
        item_id=1,
        item_kind="event",
        video_time_sec=1.0,
        period_number=1,
        label="EVT",
        clip_start_sec=0.0,
        clip_end_sec=15.0,
        fps=4,
        status=VerdictStatus.VERDICT,
        goal_cues=[GoalCue.BALL_IN_NET],
        survived=True,
    )

    payload = record.model_dump(mode="json", by_alias=True)

    assert payload["goalCues"] == ["BALL_IN_NET"]
    assert VerdictArtifactRecord.model_validate(payload).goal_cues == [GoalCue.BALL_IN_NET]


def test_recorder_writes_the_goal_cues_of_a_goal_verdict(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    goal = _candidate(sample_context, wp.GOAL)

    def responder(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        return [_verdict(item_id, goal_cues=["REFEREE_GOAL_SIGNAL"]) for item_id in ids]

    verifier, _, _ = _verifier(responder)
    result = verifier.verify(
        sample_context, [goal], [], mezzanine_path=tmp_path / "m.mp4", work_dir=tmp_path
    )
    ReplayRecorder(tmp_path / "debug", UUID(int=1)).record_verification(
        [goal], [], result, True, "model"
    )

    verdicts = load_replay_bundle(tmp_path / "debug").verdicts
    assert verdicts is not None
    assert verdicts.verdicts[0].goal_cues == [GoalCue.REFEREE_GOAL_SIGNAL]
    raw = json.loads((tmp_path / "debug" / "verifier" / "verdicts.json").read_text())
    assert raw["verdicts"][0]["goalCues"] == ["REFEREE_GOAL_SIGNAL"]


# ------------------------------------------------------------------ clip headers


def _event_header(models: FakeModels) -> str:
    return next(c for c in models.requests[-1] if isinstance(c, str) and "candidate EVENT" in c)


def _header_for(context: AnalysisContext, definition_id: EventDefinitionId, tmp_path: Path) -> str:
    verifier, models, _ = _verifier()
    verifier.verify(
        context,
        [_candidate(context, definition_id)],
        [],
        mezzanine_path=tmp_path / "m.mp4",
        work_dir=tmp_path,
    )
    return _event_header(models)


def test_goal_clip_offers_the_shot_relabels_and_asks_for_goal_cues(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    header = _header_for(sample_context, wp.GOAL, tmp_path)

    for definition_id in (wp.GOAL_CONCEDED, wp.SHOT_ON_GOAL, wp.MISSED_SHOT):
        assert f"`{_code(sample_context, definition_id)}`" in header
    assert "This is a goal clip: set `goal_cues`" in header
    assert "`PLAY_CONTINUES`" in header


def test_conceded_goal_clip_offers_save_but_never_shot_on_goal(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    header = _header_for(sample_context, wp.GOAL_CONCEDED, tmp_path)

    assert f"`{_code(sample_context, wp.SAVE)}`" in header
    assert f"`{_code(sample_context, wp.SHOT_ON_GOAL)}`" not in header


def test_shot_on_goal_clip_never_offers_a_goal_and_asks_no_goal_cues(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    header = _header_for(sample_context, wp.SHOT_ON_GOAL, tmp_path)

    assert f"`{_code(sample_context, wp.GOAL_CONCEDED)}`" not in header
    assert f"`{_code(sample_context, wp.GOAL)}`" not in header
    assert "goal_cues" not in header


# ------------------------------------------------------------------ apply_event_verdict


def _apply(
    context: AnalysisContext, candidate: Pass1EventCandidate, verdict: VerifierVerdict
) -> Pass1EventCandidate | None:
    kept, _ = apply_event_verdict(candidate, verdict, _catalog(context), PROFILE, "white")
    return kept


def test_crossbar_goal_relabels_to_shot_on_goal_and_keeps_the_bbox(
    sample_context: AnalysisContext,
) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL,
        relabel_prompt_code=_code(sample_context, wp.SHOT_ON_GOAL),
        goal_cues=[GoalCue.PLAY_CONTINUES],
    )

    kept = _apply(sample_context, goal, verdict)

    assert kept is goal
    assert goal.definition.event_definition_id == wp.SHOT_ON_GOAL
    assert goal.actor_bbox_normalized == _BBOX
    assert RELABEL_REJECTED_REASON not in goal.review_reasons


def test_goal_relabels_to_missed_shot(sample_context: AnalysisContext) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL, relabel_prompt_code=_code(sample_context, wp.MISSED_SHOT)
    )

    _apply(sample_context, goal, verdict)

    assert goal.definition.event_definition_id == wp.MISSED_SHOT
    assert goal.actor_bbox_normalized == _BBOX


def test_drop_naming_shot_on_goal_becomes_a_relabel(sample_context: AnalysisContext) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(
        verdict=VerdictKind.DROP, relabel_prompt_code=_code(sample_context, wp.SHOT_ON_GOAL)
    )

    kept = _apply(sample_context, goal, verdict)

    assert kept is goal
    assert goal.definition.event_definition_id == wp.SHOT_ON_GOAL


def test_conceded_goal_saved_by_the_tracked_goalkeeper_relabels_to_save(
    sample_context: AnalysisContext,
) -> None:
    conceded = _candidate(sample_context, wp.GOAL_CONCEDED)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL,
        relabel_prompt_code=_code(sample_context, wp.SAVE),
        goal_cues=[GoalCue.PLAY_CONTINUES],
    )

    kept = _apply(sample_context, conceded, verdict)

    assert kept is conceded
    assert conceded.definition.event_definition_id == wp.SAVE


def test_shot_on_goal_cannot_relabel_to_a_conceded_goal(sample_context: AnalysisContext) -> None:
    shot = _candidate(sample_context, wp.SHOT_ON_GOAL)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL, relabel_prompt_code=_code(sample_context, wp.GOAL_CONCEDED)
    )

    _apply(sample_context, shot, verdict)

    assert shot.definition.event_definition_id == wp.SHOT_ON_GOAL
    assert RELABEL_REJECTED_REASON in shot.review_reasons


def test_keep_with_play_continues_applies_the_named_shot_relabel(
    sample_context: AnalysisContext,
) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(
        relabel_prompt_code=_code(sample_context, wp.SHOT_ON_GOAL),
        goal_cues=[GoalCue.BALL_IN_NET, GoalCue.PLAY_CONTINUES],
    )

    _apply(sample_context, goal, verdict)

    assert goal.definition.event_definition_id == wp.SHOT_ON_GOAL
    assert GOAL_CONFIRMATION_CUES_MISSING not in goal.review_reasons


def test_unconfirmed_goal_without_a_relabel_is_kept_and_flagged(
    sample_context: AnalysisContext,
) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(goal_cues=[GoalCue.PERIOD_END])

    kept = _apply(sample_context, goal, verdict)

    assert kept is goal
    assert goal.definition.event_definition_id == wp.GOAL
    assert goal.needs_review is True
    assert GOAL_CONFIRMATION_CUES_MISSING in goal.review_reasons


def test_unconfirmed_conceded_goal_never_relabels_to_shot_on_goal(
    sample_context: AnalysisContext,
) -> None:
    conceded = _candidate(sample_context, wp.GOAL_CONCEDED)
    verdict = _verdict_model(
        acting_team="opponent",
        relabel_prompt_code=_code(sample_context, wp.SHOT_ON_GOAL),
        goal_cues=[GoalCue.PLAY_CONTINUES],
    )

    _apply(sample_context, conceded, verdict)

    assert conceded.definition.event_definition_id == wp.GOAL_CONCEDED
    assert GOAL_CONFIRMATION_CUES_MISSING in conceded.review_reasons


def test_unconfirmed_polarity_relabel_stays_a_goal_and_is_flagged(
    sample_context: AnalysisContext,
) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL,
        acting_team="opponent",
        relabel_prompt_code=_code(sample_context, wp.GOAL_CONCEDED),
        goal_cues=[GoalCue.PLAY_CONTINUES],
    )

    _apply(sample_context, goal, verdict)

    assert goal.definition.event_definition_id == wp.GOAL_CONCEDED
    assert GOAL_CONFIRMATION_CUES_MISSING in goal.review_reasons


def test_buzzer_goal_with_period_end_cues_is_kept_without_review(
    sample_context: AnalysisContext,
) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(goal_cues=[GoalCue.BALL_IN_NET, GoalCue.PERIOD_END])

    kept = _apply(sample_context, goal, verdict)

    assert kept is goal
    assert goal.definition.event_definition_id == wp.GOAL
    assert goal.review_reasons == []


def test_goal_verdict_without_goal_cues_fails_open(sample_context: AnalysisContext) -> None:
    goal = _candidate(sample_context, wp.GOAL)

    kept = _apply(sample_context, goal, _verdict_model())

    assert kept is goal
    assert goal.definition.event_definition_id == wp.GOAL
    assert goal.review_reasons == []


def test_drop_with_play_continues_still_drops_the_goal(sample_context: AnalysisContext) -> None:
    goal = _candidate(sample_context, wp.GOAL)
    verdict = _verdict_model(verdict=VerdictKind.DROP, goal_cues=[GoalCue.PLAY_CONTINUES])

    assert _apply(sample_context, goal, verdict) is None


def test_goal_cues_on_a_non_goal_clip_are_ignored(sample_context: AnalysisContext) -> None:
    shot = _candidate(sample_context, wp.SHOT_ON_GOAL)
    verdict = _verdict_model(goal_cues=[GoalCue.PLAY_CONTINUES])

    kept = _apply(sample_context, shot, verdict)

    assert kept is shot
    assert shot.definition.event_definition_id == wp.SHOT_ON_GOAL
    assert shot.review_reasons == []


# A cue-driven Save of a conceded goal belongs to the tracked team.
def test_keep_of_a_conceded_goal_with_play_continues_becomes_a_tracked_save(
    sample_context: AnalysisContext,
) -> None:
    conceded = _candidate(sample_context, wp.GOAL_CONCEDED)
    verdict = _verdict_model(
        acting_team="opponent",
        relabel_prompt_code=_code(sample_context, wp.SAVE),
        goal_cues=[GoalCue.PLAY_CONTINUES],
    )

    kept = _apply(sample_context, conceded, verdict)

    assert kept is conceded
    assert conceded.definition.event_definition_id == wp.SAVE
    assert conceded.acting_team == "tracked"


def test_ordinary_opponent_event_is_still_dropped(sample_context: AnalysisContext) -> None:
    shot = _candidate(sample_context, wp.SHOT_ON_GOAL)

    assert _apply(sample_context, shot, _verdict_model(acting_team="opponent")) is None


def test_explicit_relabel_of_a_conceded_goal_to_an_opponent_save_is_still_dropped(
    sample_context: AnalysisContext,
) -> None:
    conceded = _candidate(sample_context, wp.GOAL_CONCEDED)
    verdict = _verdict_model(
        verdict=VerdictKind.RELABEL,
        acting_team="opponent",
        relabel_prompt_code=_code(sample_context, wp.SAVE),
    )

    assert _apply(sample_context, conceded, verdict) is None


# ------------------------------------------------------------------ cascade (pure)


def _event_record(
    submitted: EventDefinitionId,
    final: EventDefinitionId | None = None,
    *,
    survived: bool = True,
    time_sec: float = _GOAL_SEC,
) -> VerdictRecord:
    return VerdictRecord(
        item_id=1,
        is_anchor=False,
        video_time_sec=time_sec,
        period_number=1,
        label="EVT",
        clip_start_sec=time_sec - 3.0,
        clip_end_sec=time_sec + 12.0,
        fps=4,
        status=VerdictStatus.VERDICT,
        event_definition_id=submitted,
        final_event_definition_id=submitted if final is None else final,
        survived=survived,
    )


def _goal_pair(
    reason: StoppageReason | None = StoppageReason.GOAL, start_sec: float = _GOAL_SEC + 1.5
) -> list[Pass1AnchorCandidate]:
    return [_anchor(start_sec, START, reason), _anchor(start_sec + 25.0, END)]


def _cascade(
    records: list[VerdictRecord],
    anchors: list[Pass1AnchorCandidate],
    events: list[Pass1EventCandidate] | None = None,
):
    return cascade_rejected_goal_stoppages(records, events or [], anchors, PROFILE)


def test_dropped_goal_removes_its_goal_stoppage_pair() -> None:
    pair = _goal_pair()

    result = _cascade([_event_record(wp.GOAL, survived=False)], pair)

    assert result.anchors == []
    assert result.removed == pair
    assert len(result.warnings) == 2
    assert all(w.startswith(REJECTED_GOAL_STOPPAGE_DROPPED) for w in result.warnings)


def test_goal_relabeled_to_shot_on_goal_removes_its_goal_stoppage_pair() -> None:
    pair = _goal_pair()

    result = _cascade([_event_record(wp.GOAL, wp.SHOT_ON_GOAL)], pair)

    assert result.anchors == []
    assert result.removed == pair


@pytest.mark.parametrize(
    "reason",
    [
        StoppageReason.TIMEOUT,
        StoppageReason.PENALTY,
        StoppageReason.TECHNICAL,
        StoppageReason.PERIOD_END,
        None,
    ],
)
def test_non_goal_stoppage_two_seconds_after_a_rejected_goal_is_kept(
    reason: StoppageReason | None,
) -> None:
    pair = _goal_pair(reason, start_sec=_GOAL_SEC + 2.0)

    result = _cascade([_event_record(wp.GOAL, survived=False)], pair)

    assert result.anchors == pair
    assert result.removed == []
    assert result.warnings == []


@pytest.mark.parametrize(
    ("submitted", "final"),
    [(wp.GOAL, wp.GOAL_CONCEDED), (wp.GOAL_CONCEDED, wp.GOAL)],
)
def test_polarity_relabel_keeps_the_goal_stoppage(
    submitted: EventDefinitionId, final: EventDefinitionId
) -> None:
    pair = _goal_pair()

    result = _cascade([_event_record(submitted, final)], pair)

    assert result.anchors == pair


def test_goal_stoppage_shared_with_a_surviving_goal_is_kept() -> None:
    pair = _goal_pair()
    surviving = make_candidate(make_context(), "Goal", time_sec=_GOAL_SEC + 0.5)

    result = _cascade([_event_record(wp.GOAL, survived=False)], pair, [surviving])

    assert result.anchors == pair


def test_goal_stoppage_outside_the_own_window_is_kept() -> None:
    pair = _goal_pair(start_sec=_GOAL_SEC + _rules().post_sec + 0.5)

    result = _cascade([_event_record(wp.GOAL, survived=False)], pair)

    assert result.anchors == pair


def test_cascade_keeps_other_stoppages_and_preexisting_orphan_ends() -> None:
    orphan_end = _anchor(20.0, END)
    rejected_pair = _goal_pair()
    other_pair = _goal_pair(start_sec=300.0)
    anchors = [orphan_end, *rejected_pair, *other_pair]

    result = _cascade([_event_record(wp.GOAL, survived=False)], anchors)

    assert result.anchors == [orphan_end, *other_pair]
    assert result.removed == rejected_pair


def test_rejected_goal_end_never_closes_an_earlier_unpaired_start() -> None:
    open_timeout = _anchor(80.0, START, StoppageReason.TIMEOUT)
    goal_start = _anchor(_GOAL_SEC + 1.0, START, StoppageReason.GOAL)
    goal_end = _anchor(_GOAL_SEC + 4.0, END)

    result = _cascade(
        [_event_record(wp.GOAL, survived=False)], [open_timeout, goal_start, goal_end]
    )

    assert result.anchors == [open_timeout]
    assert result.removed == [goal_start, goal_end]


def test_cascade_skips_a_stoppage_that_ended_before_the_rejected_goal() -> None:
    technical = [_anchor(_GOAL_SEC - 0.8, START, StoppageReason.TECHNICAL), _anchor(99.8, END)]
    goal_pair = _goal_pair(start_sec=_GOAL_SEC + 1.5)

    result = _cascade([_event_record(wp.GOAL, survived=False)], [*technical, *goal_pair])

    assert result.anchors == technical
    assert result.removed == goal_pair


def test_cross_check_skips_a_stoppage_that_ended_before_the_goal() -> None:
    goal = make_candidate(make_context(), "Goal", time_sec=_GOAL_SEC)
    judgements = [
        stoppage_judgement(START, _GOAL_SEC - 0.8, rejected=False, confidence=0.95),
        stoppage_judgement(END, 99.8, rejected=False, confidence=0.95),
        stoppage_judgement(START, _GOAL_SEC + 1.5, rejected=True, confidence=0.95),
        stoppage_judgement(END, 126.5, rejected=False, confidence=0.95),
    ]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.dropped == [goal]
    assert check.decisions[0].rejected.video_time_sec == pytest.approx(_GOAL_SEC + 1.5)


@pytest.mark.parametrize(
    "record",
    [
        _event_record(wp.SHOT_ON_GOAL, survived=False),
        _event_record(wp.GOAL),
        _event_record(wp.GOAL_CONCEDED, wp.GOAL),
    ],
)
def test_only_dropped_or_relabeled_away_goals_are_rejected(record: VerdictRecord) -> None:
    assert is_rejected_goal(record, PROFILE.goal_event_ids) is False


def test_cascade_is_disabled_without_goal_stoppage_rules() -> None:
    pair = _goal_pair()

    result = cascade_rejected_goal_stoppages(
        [_event_record(wp.GOAL, survived=False)], [], pair, DefaultProfile()
    )

    assert result.anchors == pair


# ------------------------------------------------------------------ release-time windows


@pytest.mark.parametrize("whistle_delay_sec", [0.5, 1.0, 2.0, 2.5])
def test_release_time_goal_still_owns_its_whistle_stoppage(whistle_delay_sec: float) -> None:
    rules = _rules()
    goal = make_candidate(make_context(), "Goal", time_sec=_GOAL_SEC)
    judgement = stoppage_judgement(
        START, _GOAL_SEC + whistle_delay_sec, rejected=True, confidence=0.95
    )

    check = cross_check_goal_stoppages([goal], [judgement], PROFILE)

    assert rules.pre_sec == pytest.approx(1.0)
    assert rules.post_sec == pytest.approx(5.0)
    assert check.dropped == [goal]


@pytest.mark.parametrize("whistle_delay_sec", [0.5, 2.5])
def test_release_time_goal_is_never_dead_time(whistle_delay_sec: float) -> None:
    goal = make_candidate(make_context(), "Goal", time_sec=_GOAL_SEC)
    start = _GOAL_SEC + whistle_delay_sec
    anchors = [_anchor(start, START, StoppageReason.GOAL), _anchor(start + 30.0, END)]

    kept, warnings = filter_dead_time_events([goal], anchors)

    assert DEFAULT_POST_GOAL_GRACE_SEC == pytest.approx(6.0)
    assert kept == [goal]
    assert warnings == []


# ------------------------------------------------------------------ VerificationStage.run


class _RecordingClipVerifier(GeminiClipVerifier):
    """The real clip verifier on a fake model; back-tracking requests are only recorded.

    Anchor clips are kept; event clips are answered from ``event_answers`` by their item id in
    the event phase (``keep`` when absent).
    """

    def __init__(self, event_answers: dict[int, dict[str, Any]]) -> None:
        self.backtracked: list[GoalBacktrackRequest] = []
        self._event_answers = event_answers
        super().__init__(
            api_key="test-key",
            ffmpeg_client=FakeFFmpeg(),  # type: ignore[arg-type]
            client=SimpleNamespace(models=FakeModels(self._respond)),
        )

    def _respond(self, ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        event_ids = {
            int(match.group(1))
            for item in contents
            if isinstance(item, str) and (match := _EVENT_HEADER.match(item))
        }
        return [
            _verdict(item_id, **self._event_answers.get(item_id, {}))
            if item_id in event_ids
            else _verdict(item_id)
            for item_id in ids
        ]

    def backtrack_goals(self, context, requests, mezzanine_path, work_dir, cancel_event=None):
        self.backtracked.extend(requests)
        return GoalBacktrackResponse()


_EVENT_HEADER = re.compile(r"Clip (\d+) \([^)]*\): candidate EVENT ")


def _run_stage(
    tmp_path: Path,
    events: list[Pass1EventCandidate],
    anchors: list[Pass1AnchorCandidate],
    event_answers: dict[int, dict[str, Any]],
):
    verifier = _RecordingClipVerifier(event_answers)
    result = VerificationStage(verifier, _settings()).run(
        _job(events, anchors, tmp_path), _resolution()
    )
    return result, verifier


def _records_of(result, anchors: list[Pass1AnchorCandidate]) -> list[VerdictRecord]:
    ids = {id(anchor) for anchor in anchors}
    return [record for record in result.verdicts if record.subject_object_id in ids]


def _crossbar_answer(context: AnalysisContext) -> dict[str, Any]:
    return {
        "verdict": "keep",
        "relabel_prompt_code": _code(context, wp.SHOT_ON_GOAL),
        "goal_cues": ["PLAY_CONTINUES"],
    }


def test_stage_drops_the_goal_stoppage_of_a_goal_relabeled_to_shot_on_goal(
    tmp_path: Path,
) -> None:
    context = make_context()
    goal = _candidate(context, wp.GOAL)
    pair = _goal_pair()

    result, verifier = _run_stage(tmp_path, [goal], pair, {1: _crossbar_answer(context)})

    assert [e.definition.event_definition_id for e in result.events] == [wp.SHOT_ON_GOAL]
    assert not any(anchor in result.anchors for anchor in pair)
    assert [record.survived for record in _records_of(result, pair)] == [False, False]
    assert any(w.startswith(REJECTED_GOAL_STOPPAGE_DROPPED) for w in result.warnings)
    assert verifier.backtracked == []


def test_stage_drops_the_goal_stoppage_of_a_dropped_goal(tmp_path: Path) -> None:
    goal = _candidate(make_context(), wp.GOAL)
    pair = _goal_pair()

    result, verifier = _run_stage(tmp_path, [goal], pair, {1: {"verdict": "drop"}})

    assert result.events == []
    assert not any(anchor in result.anchors for anchor in pair)
    assert [record.survived for record in _records_of(result, pair)] == [False, False]
    assert verifier.backtracked == []


def test_stage_keeps_a_timeout_two_seconds_after_a_rejected_goal(tmp_path: Path) -> None:
    goal = _candidate(make_context(), wp.GOAL)
    pair = _goal_pair(StoppageReason.TIMEOUT, start_sec=_GOAL_SEC + 2.0)

    result, _ = _run_stage(tmp_path, [goal], pair, {1: {"verdict": "drop"}})

    assert all(anchor in result.anchors for anchor in pair)
    assert [record.survived for record in _records_of(result, pair)] == [True, True]
    assert not any(w.startswith(REJECTED_GOAL_STOPPAGE_DROPPED) for w in result.warnings)


def test_stage_keeps_the_goal_stoppage_after_a_polarity_relabel(tmp_path: Path) -> None:
    context = make_context()
    goal = _candidate(context, wp.GOAL)
    pair = _goal_pair()
    answer = {
        "verdict": "relabel",
        "relabel_prompt_code": _code(context, wp.GOAL_CONCEDED),
        "acting_team": "opponent",
        "goal_cues": ["BALL_IN_NET"],
    }

    result, verifier = _run_stage(tmp_path, [goal], pair, {1: answer})

    assert [e.definition.event_definition_id for e in result.events] == [wp.GOAL_CONCEDED]
    assert all(anchor in result.anchors for anchor in pair)
    assert [request.goal for request in verifier.backtracked] == [goal]


def test_stage_back_tracks_only_the_surviving_goal(tmp_path: Path) -> None:
    context = make_context()
    crossbar = _candidate(context, wp.GOAL)
    real = _candidate(context, wp.GOAL, time_sec=400.0)
    real_pair = _goal_pair(start_sec=401.5)
    answers = {1: _crossbar_answer(context), 2: {"goal_cues": ["BALL_IN_NET"]}}

    result, verifier = _run_stage(tmp_path, [crossbar, real], [*_goal_pair(), *real_pair], answers)

    assert [e.definition.event_definition_id for e in result.events] == [
        wp.SHOT_ON_GOAL,
        wp.GOAL,
    ]
    assert [request.goal for request in verifier.backtracked] == [real]
    assert result.anchors == real_pair


# ------------------------------------------------------------------ prompt snapshots


def _rendered_rules(blocks) -> str:
    return "\n\n".join(block.format() for block in blocks)


def test_pass1_prompt_states_the_shot_outcome_and_release_time_rules(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=120.0, path=tmp_path / "c0.mp4")
    prompt = Pass1PromptBuilder().build_chunk_prompt(sample_context, chunk)

    for line in (
        "- `Shot on Goal` vs `Shot Blocked` vs `Missed Shot` vs `Goal`: a confirmed goal-line "
        "crossing always wins.",
        "A shot that hits the goalpost or crossbar and does NOT cross the goal line (it "
        "rebounds back into play or goes out) or is saved by the goalkeeper is a "
        "`Shot on Goal`, NEVER a `Missed Shot` and NEVER a `Goal`.",
        "A shot that deflects off the goalpost or crossbar and crosses the goal line into the "
        "net is a `Goal`.",
        "A shot that is blocked or deflected away from the goal by an opponent field player before "
        "it reaches the goalkeeper or the goal frame is a `Shot Blocked`, NEVER a `Missed Shot`.",
        "A shot that clearly misses wide or over the goal frame without being saved by the "
        "goalkeeper or blocked by a field player is a `Missed Shot`.",
        "### Shot And Goal Timestamps",
        "- Timestamp every shot (`Shot on Goal`, `Shot Blocked`, `Missed Shot`) and every goal "
        "(`Goal` POSITIVE / NEGATIVE, `Own Goal`) at BALL RELEASE: the moment the shooter's hand "
        "releases the ball.",
        "- NEVER timestamp a shot or a goal at the net impact, the goalpost or crossbar "
        "rebound, the field player's block, the goalkeeper save or the referee whistle; these "
        "come later than the release.",
        "- Only when the centre restart is visible in the chunk",
    ):
        assert line in prompt


def test_verifier_prompt_states_the_goal_confirmation_cues(
    sample_context: AnalysisContext,
) -> None:
    prompt = build_verifier_prompt(sample_context, [])

    for line in (
        "### Goal Confirmation Cues",
        "- `BALL_IN_NET`: the ball stays in the net or clearly crosses behind the goal line;",
        "- `REFEREE_GOAL_SIGNAL`: the referee's goal whistle and goal arm signal;",
        "- `GK_RETRIEVES_TO_CENTRE`: the goalkeeper retrieves the ball from the net and passes "
        "it toward the centre instead of launching an attack;",
        "- `TEAMS_RETURN_TO_HALVES`: BOTH teams stop live play and swim back to their own "
        "halves to line up;",
        "- `PERIOD_END`: for a goal at the period buzzer, the period-end cues (horn or buzzer, "
        "teams leaving or lining up for the break) replace `TEAMS_RETURN_TO_HALVES`;",
        "- `PLAY_CONTINUES`: live play continues after the shot (a rebound contest, a save and "
        "outlet, a counterattack, or a post or crossbar rebound staying in play).",
        "whose ball hit the goalpost or crossbar or was saved by the opponent goalkeeper, answer "
        "`relabel` with `Shot on Goal`; when it was blocked by an opponent field player, answer "
        "`relabel` with `Shot Blocked`; when it missed wide or over the goal frame, answer "
        "`relabel` with `Missed Shot`.",
        "- For a conceded `Goal` (NEGATIVE) that the tracked goalkeeper saved, answer `relabel` "
        "with `Save`.",
        "never relabel a conceded goal to `Shot on Goal`.",
        "10. `goal_cues`: an array of the post-goal cues observed in a goal clip",
    ):
        assert line in prompt


def test_verifier_prompt_states_the_shot_outcome_and_release_time_rules(
    sample_context: AnalysisContext,
) -> None:
    prompt = build_verifier_prompt(sample_context, [])

    assert "### Shot Outcome And Timing" in prompt
    assert "does NOT cross the goal line (it rebounds back into play or goes out)" in prompt
    assert "deflects off the goalpost or crossbar and crosses the goal line into the net is a " in (
        prompt
    )
    assert "it reaches the goalkeeper or the goal frame is a `Shot Blocked`" in prompt
    assert "block, save or goal whistle normally comes 0.5-2.0 s AFTER the claimed moment" in prompt
    assert "Never reject a shot or a goal only because the whistle" in prompt


def test_verifier_prompt_no_longer_claims_the_restart_is_in_the_goal_clip(
    sample_context: AnalysisContext,
) -> None:
    prompt = build_verifier_prompt(sample_context, [])

    assert "so the centre restart is visible" not in prompt
    assert "including that restart" not in prompt
    assert "long after the clip ends; never require it." in prompt
    assert "goal scored into the tracked team's DEFENDING goal" in prompt


def test_goal_rules_never_leak_match_timestamps_or_event_ids(
    sample_context: AnalysisContext,
) -> None:
    rendered = _rendered_rules((*PROFILE.pass1_rules, *PROFILE.verifier_rules))
    verifier_prompt = build_verifier_prompt(sample_context, [])

    assert _MATCH_TIMESTAMP.search(rendered) is None
    assert _MATCH_TIMESTAMP.search(verifier_prompt) is None
    assert _MATCH_EVENT_ID.search(rendered) is None
    assert _MATCH_EVENT_ID.search(verifier_prompt) is None
