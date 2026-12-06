"""Tests for the TTA stoppage clock rule, structured stoppage reasons and their filters (#211)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from google.genai import types as genai_types
from pydantic import ValidationError

from tests.support import make_candidate, make_context
from tests.test_verifier import _verdict, _verifier
from video_analyzer.debug import load_replay_bundle
from video_analyzer.debug.models import (
    AnchorInputRecord,
    AnchorOutputRecord,
    AnchorReconciliationArtifact,
    Pass1ChunkRawArtifact,
    VerdictArtifactRecord,
    VerdictsArtifact,
)
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.eval.goal_stoppage_replay import (
    SOURCE_DRAFT_WARNINGS,
    artifact_judgements,
    draft_judgements,
    replay_clip_budget,
    replay_goal_stoppages,
)
from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_decisions import AnchorDecisionKind
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler
from video_analyzer.pass1.gemini_client import (
    GeminiPass1Analyzer,
    Pass1RequestInfo,
    _build_pass1_response_schema,
)
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
    Pass1RawAnchor,
)
from video_analyzer.pass1.prompt_builder import Pass1PromptBuilder
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import (
    DEFAULT_ANCHOR_CLIP_WINDOW,
    STOPPAGE_REASON_NOT_CLOCK_STOPPING,
    ClipWindow,
    DefaultProfile,
    StoppageClockRule,
    StoppageReason,
    WaterPoloProfile,
)
from video_analyzer.verifier.apply import RetimeBounds, apply_anchor_verdict
from video_analyzer.verifier.clip_budget import estimate_clip_budget
from video_analyzer.verifier.goal_stoppage import (
    cross_check_goal_stoppages,
    is_stoppage_reason_rejected,
    judgements_from_records,
)
from video_analyzer.verifier.models import (
    GOAL_WITHOUT_STOPPAGE_REASON,
    VerdictKind,
    VerdictRecord,
    VerdictStatus,
    VerifierBatchResponse,
    VerifierVerdict,
)
from video_analyzer.verifier.prompt import (
    ClipDescriptor,
    build_clip_header,
    build_verifier_prompt,
    build_verifier_response_schema,
)

PROFILE = WaterPoloProfile()
RULE = PROFILE.stoppage_clock_rule
CLOCK_STOPPING = (
    StoppageReason.GOAL,
    StoppageReason.TIMEOUT,
    StoppageReason.PENALTY,
    StoppageReason.TECHNICAL,
    StoppageReason.PERIOD_END,
)
NON_CLOCK_STOPPING = (
    StoppageReason.EXCLUSION,
    StoppageReason.FREE_THROW,
    StoppageReason.CORNER_THROW,
    StoppageReason.GOAL_THROW,
    StoppageReason.OTHER_WHISTLE,
)
# A match timestamp such as 709.8s, 1085s or 1318 s must never reach a prompt.
_MATCH_TIMESTAMP = re.compile(r"\b\d{3,}(\.\d+)?\s?s\b")


def _rule() -> StoppageClockRule:
    assert RULE is not None
    return RULE


def _chunk(tmp_path: Path, index: int = 0, start: float = 0.0, end: float = 120.0) -> VideoChunk:
    return VideoChunk(index=index, start_sec=start, end_sec=end, path=tmp_path / f"c{index}.mp4")


def _raw(
    time_sec: float,
    anchor_type: TimeAnchorType,
    reason: StoppageReason | None = None,
    confidence: float = 0.9,
) -> Pass1RawAnchor:
    return Pass1RawAnchor(
        time_sec=time_sec,
        period_number=1,
        type=anchor_type,
        confidence=confidence,
        stoppage_reason=reason,
    )


def _anchor(
    time_sec: float, anchor_type: TimeAnchorType, reason: StoppageReason | None = None
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=1,
        type=anchor_type,
        confidence=0.8,
        stoppage_reason=reason,
    )


def _pass1_prompt(context: AnalysisContext, tmp_path: Path) -> str:
    return Pass1PromptBuilder().build_chunk_prompt(context, _chunk(tmp_path))


# ------------------------------------------------------------------ profile rule


def test_stoppage_reason_enum_covers_clock_stopping_and_excluded_whistles() -> None:
    assert [reason.value for reason in StoppageReason] == [
        "goal",
        "timeout",
        "penalty",
        "technical",
        "period_end",
        "exclusion",
        "free_throw",
        "corner_throw",
        "goal_throw",
        "other_whistle",
    ]


def test_water_polo_rule_splits_every_reason_into_stopping_or_excluded() -> None:
    rule = _rule()

    assert rule.clock_stopping_reasons == frozenset(CLOCK_STOPPING)
    assert rule.excluded_reasons == frozenset(NON_CLOCK_STOPPING)
    assert rule.clock_stopping_reasons | rule.excluded_reasons == frozenset(StoppageReason)


@pytest.mark.parametrize("reason", CLOCK_STOPPING)
def test_clock_stopping_reasons_stop_the_clock(reason: StoppageReason) -> None:
    assert _rule().stops_clock(reason) is True


@pytest.mark.parametrize("reason", NON_CLOCK_STOPPING)
def test_excluded_reasons_never_stop_the_clock(reason: StoppageReason) -> None:
    assert _rule().stops_clock(reason) is False


def test_neutral_profile_has_no_stoppage_clock_rule() -> None:
    assert DefaultProfile().stoppage_clock_rule is None


def test_rule_rejects_a_reason_that_both_stops_and_never_stops_the_clock() -> None:
    overlapping = frozenset({StoppageReason.GOAL})

    with pytest.raises(ValueError, match="goal"):
        StoppageClockRule(clock_stopping_reasons=overlapping, excluded_reasons=overlapping)


# ------------------------------------------------------------------ prompt snapshots


def test_pass1_prompt_renders_the_stoppage_clock_rule_block(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    prompt = _pass1_prompt(sample_context, tmp_path)

    expected = "\n".join(
        (
            "### Stoppage Clock Rule",
            "- The game clock stops ONLY on a referee whistle for one of these reasons: `goal` "
            "(a goal scored or conceded); `timeout` (a team timeout requested by either team); "
            "`penalty` (a penalty award); `technical` (a technical delay: injury, lost cap, goal "
            "or equipment fix, referee review); `period_end` (the end of a period). Report a "
            "`StoppageStart` ONLY on such a whistle.",
            "- These whistles NEVER stop the clock, even when a whistle sounds: `exclusion` (an "
            "exclusion: the long whistle, play goes on with a numerical advantage); `free_throw` "
            "(an ordinary free throw); `corner_throw` (a corner throw); `goal_throw` (a goal "
            "throw); `other_whistle` (any other whistle that does not halt play). Never report a "
            "`StoppageStart` / `StoppageEnd` pair for them: play continues.",
            "- Set `stoppage_reason` on EVERY `StoppageStart` to the reason of its whistle: "
            "`goal`, `timeout`, `penalty`, `technical`, `period_end`. When a whistle you "
            "considered does not stop the clock, classify it explicitly as `exclusion`, "
            "`free_throw`, `corner_throw`, `goal_throw`, `other_whistle` instead of guessing a "
            "clock-stopping reason. Set `stoppage_reason` to null for `PeriodStart`, `PeriodEnd` "
            "and `StoppageEnd`.",
        )
    )
    assert expected in prompt


def test_pass1_prompt_renders_restart_and_penalty_timeout_blocks(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    prompt = _pass1_prompt(sample_context, tmp_path)

    expected = "\n".join(
        (
            "### Restart Whistle (`StoppageEnd`)",
            "- Mark `StoppageEnd` ONLY on the actual restart whistle, when the ball is put back "
            "into live play.",
            "- NOT on an earlier intermediate whistle of the same stoppage: a referee call-back "
            "of the players, a substitution warning or hurry whistle, or a premature whistle cut "
            "off before the ball is put in play.",
            "- When several whistles sound during one stoppage, the restart is the one right "
            "after which the ball is in play and the players move with it.",
            "",
            "### Penalty And Timeout Cues",
            "- Penalty award cues: a referee whistle followed by an arm signal pointing to the "
            "5 m line; players clearing the 5 m zone while one shooter sets up in front of the "
            "goal.",
            "- Timeout cues: a coach or team official requesting the timeout with a hand signal "
            "at the bench; a referee timeout whistle and signal; players of both teams swimming "
            "toward their benches.",
            "- A penalty award and a timeout of either team both stop the clock: report each as "
            "a `StoppageStart` (`stoppage_reason` `penalty` or `timeout`), even when no goal is "
            "scored around it.",
        )
    )
    assert expected in prompt


def test_pass1_anchor_cues_and_dead_time_agree_with_the_rule(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    prompt = _pass1_prompt(sample_context, tmp_path)

    assert (
        "`StoppageStart` (a whistle that stops the clock: goal, timeout, penalty award, "
        "technical delay or end of period, never a free throw, corner throw, goal throw or "
        "exclusion)" in prompt
    )
    assert (
        "`StoppageEnd` (the actual restart whistle when the ball is put back into live play, "
        "NOT the first whistle after a goal nor an earlier call-back, substitution or premature "
        "whistle)" in prompt
    )
    assert "during timeouts, penalty awards until the penalty throw, technical delays" in prompt
    assert "The long exclusion whistle does NOT stop the clock" in prompt
    assert "timeout/goal/review pause" not in prompt


def test_neutral_profile_prompts_have_no_stoppage_clock_rule(tmp_path: Path) -> None:
    context = make_context(profile=DefaultProfile())

    assert "Stoppage Clock Rule" not in _pass1_prompt(context, tmp_path)
    assert "Stoppage Clock Rule" not in build_verifier_prompt(context, [])


def test_verifier_prompt_renders_the_stoppage_clock_check(
    sample_context: AnalysisContext,
) -> None:
    prompt = build_verifier_prompt(sample_context, [])

    for line in (
        "### Stoppage Clock Rule",
        "- For every `StoppageStart` clip set `stoppage_reason` to what the whistle at the "
        "claimed moment really was: one of `goal`, `timeout`, `penalty`, `technical`, "
        "`period_end`, `exclusion`, `free_throw`, `corner_throw`, `goal_throw`, "
        "`other_whistle`. Set `stoppage_reason` to null for event clips and for every other "
        "anchor type.",
        "- `keep` a `StoppageStart` only when its whistle stops the clock. A whistle that never "
        "stops the clock is not a stoppage: answer `drop` and still report its "
        "`stoppage_reason`.",
        "- `StoppageStart` clips run on for several seconds after the whistle. Play that goes "
        "on immediately, without the players resetting, marks a whistle that never stops the "
        "clock (one of `exclusion`, `free_throw`, `corner_throw`, `goal_throw`, "
        "`other_whistle`). A whistle for a clock-stopping reason (`goal`, `timeout`, "
        "`penalty`, `technical`, `period_end`) is still kept even when play resumes after only "
        "a brief delay, for example a short `technical` delay such as a lost cap.",
        "### Restart Whistle (`StoppageEnd`)",
        "- When the claimed `StoppageEnd` sits on such an earlier intermediate whistle and the "
        "real restart whistle comes later in the clip, answer `retime` with the offset of the "
        "real restart instead of `keep` or `drop`.",
        "### Penalty And Timeout Cues",
        "- Penalty award cues: a referee whistle followed by an arm signal pointing to the 5 m "
        "line; players clearing the 5 m zone while one shooter sets up in front of the goal.",
    ):
        assert line in prompt


def test_prompts_never_leak_match_timestamps(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    rule = _rule()
    rendered = "\n\n".join(
        block.format() for block in (*rule.pass1_blocks(), *rule.verifier_blocks())
    )

    assert _MATCH_TIMESTAMP.search(rendered) is None
    assert _MATCH_TIMESTAMP.search(build_verifier_prompt(sample_context, [])) is None


def test_stoppage_start_clip_header_states_the_claimed_reason() -> None:
    clip = ClipDescriptor(
        item_id=3,
        is_anchor=True,
        label="StoppageStart",
        period_number=2,
        candidate_offset_sec=2.0,
        clip_duration_sec=10.0,
        asks_stoppage_reason=True,
        claimed_stoppage_reason=StoppageReason.PENALTY,
    )

    header = build_clip_header(clip)

    assert "Pass 1 claimed stoppage reason `penalty` for this whistle." in header
    assert "Report `stoppage_reason` from the enum" in header


def test_stoppage_start_clip_header_asks_for_a_reason_even_without_a_claim() -> None:
    clip = ClipDescriptor(
        item_id=3,
        is_anchor=True,
        label="StoppageStart",
        period_number=2,
        candidate_offset_sec=2.0,
        clip_duration_sec=10.0,
        asks_stoppage_reason=True,
    )

    header = build_clip_header(clip)

    assert "Pass 1 claimed" not in header
    assert "Report `stoppage_reason` from the enum" in header


def test_other_clip_headers_do_not_ask_for_a_stoppage_reason() -> None:
    clip = ClipDescriptor(
        item_id=1,
        is_anchor=True,
        label="StoppageEnd",
        period_number=1,
        candidate_offset_sec=3.0,
        clip_duration_sec=18.0,
    )

    assert "stoppage_reason" not in build_clip_header(clip)


# ------------------------------------------------------------------ schemas and parsers


def _schema_property(schema: Any, name: str) -> dict[str, Any]:
    return schema.model_dump(exclude_none=True)["properties"][name]


def test_pass1_anchor_schema_requires_a_nullable_stoppage_reason_enum() -> None:
    schema = _build_pass1_response_schema(genai_types)
    anchor = schema.properties["time_anchors"].items

    reason = _schema_property(anchor, "stoppage_reason")

    assert reason["enum"] == [item.value for item in StoppageReason]
    assert reason["nullable"] is True
    assert reason["type"] == genai_types.Type.STRING
    assert "stoppage_reason" in anchor.required


def test_verifier_schema_requires_a_nullable_stoppage_reason_enum() -> None:
    schema = build_verifier_response_schema(genai_types)
    verdict = schema.properties["verdicts"].items

    reason = _schema_property(verdict, "stoppage_reason")

    assert reason["enum"] == [item.value for item in StoppageReason]
    assert reason["nullable"] is True
    assert "stoppage_reason" in verdict.required


@pytest.mark.parametrize("reason", [*CLOCK_STOPPING, *NON_CLOCK_STOPPING])
def test_pass1_parser_accepts_every_stoppage_reason(reason: StoppageReason) -> None:
    payload = {
        "period_events": [],
        "time_anchors": [
            {
                "time_sec": 4.0,
                "period_number": 1,
                "type": "StoppageStart",
                "confidence": 0.9,
                "stoppage_reason": reason.value,
            }
        ],
    }

    result = GeminiPass1Analyzer._validate_payload_dict(payload, 0)

    assert result.time_anchors[0].stoppage_reason == reason


def test_pass1_parser_accepts_null_and_missing_reasons_for_other_anchors() -> None:
    payload = {
        "period_events": [],
        "time_anchors": [
            {
                "time_sec": 1.0,
                "period_number": 1,
                "type": "PeriodStart",
                "confidence": 0.9,
                "stoppage_reason": None,
            },
            {"time_sec": 9.0, "period_number": 1, "type": "StoppageEnd", "confidence": 0.9},
        ],
    }

    result = GeminiPass1Analyzer._validate_payload_dict(payload, 0)

    assert [anchor.stoppage_reason for anchor in result.time_anchors] == [None, None]


def test_pass1_parser_rejects_an_unknown_stoppage_reason() -> None:
    raw = {
        "time_sec": 4.0,
        "period_number": 1,
        "type": "StoppageStart",
        "confidence": 0.9,
        "stoppage_reason": "shot_clock",
    }

    with pytest.raises(ValidationError):
        Pass1RawAnchor.model_validate(raw)


def test_pass1_response_with_an_unknown_reason_fails_schema_validation() -> None:
    payload = {
        "period_events": [],
        "time_anchors": [
            {
                "time_sec": 4.0,
                "period_number": 1,
                "type": "StoppageStart",
                "confidence": 0.9,
                "stoppage_reason": "brawl",
            }
        ],
    }

    with pytest.raises(RuntimeError, match="schema validation"):
        GeminiPass1Analyzer._validate_payload_dict(payload, 0)


@pytest.mark.parametrize("reason", [*CLOCK_STOPPING, *NON_CLOCK_STOPPING])
def test_verifier_parser_accepts_every_stoppage_reason(reason: StoppageReason) -> None:
    payload = {"verdicts": [_verdict(1, stoppage_reason=reason.value)]}

    parsed = VerifierBatchResponse.model_validate(payload)

    assert parsed.verdicts[0].stoppage_reason == reason


def test_verifier_parser_accepts_a_null_reason_for_event_verdicts() -> None:
    parsed = VerifierBatchResponse.model_validate(
        {"verdicts": [_verdict(1, stoppage_reason=None), _verdict(2)]}
    )

    assert [verdict.stoppage_reason for verdict in parsed.verdicts] == [None, None]


def test_verifier_parser_rejects_an_unknown_stoppage_reason() -> None:
    raw = _verdict(1, stoppage_reason="brawl")

    with pytest.raises(ValidationError):
        VerifierVerdict.model_validate(raw)


# ------------------------------------------------------------------ Pass 1 reconciliation filter


def _reconcile(tmp_path: Path, raws: list[Pass1RawAnchor], rule: StoppageClockRule | None = RULE):
    result = Pass1ChunkResult(time_anchors=raws)
    return AnchorReconciler().reconcile_detailed(
        [(_chunk(tmp_path), result)], total_duration_sec=120.0, stoppage_clock_rule=rule
    )


@pytest.mark.parametrize("reason", NON_CLOCK_STOPPING)
def test_reconciler_drops_a_non_clock_stopping_stoppage_start(
    tmp_path: Path, reason: StoppageReason
) -> None:
    detailed = _reconcile(
        tmp_path,
        [
            _raw(10.0, TimeAnchorType.STOPPAGE_START, reason),
            _raw(30.0, TimeAnchorType.STOPPAGE_END),
        ],
    )

    assert all(a.type != TimeAnchorType.STOPPAGE_START for a in detailed.anchors)
    decision = detailed.decisions[0]
    assert decision.kind == AnchorDecisionKind.IGNORED_NON_CLOCK_STOPPING
    assert STOPPAGE_REASON_NOT_CLOCK_STOPPING in decision.reason
    assert reason.value in decision.reason
    assert any(STOPPAGE_REASON_NOT_CLOCK_STOPPING in warning for warning in detailed.warnings)


def test_reconciler_drops_the_non_clock_stopping_start_before_pairing(tmp_path: Path) -> None:
    detailed = _reconcile(
        tmp_path,
        [
            _raw(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.FREE_THROW),
            _raw(40.0, TimeAnchorType.STOPPAGE_START, StoppageReason.TIMEOUT),
            _raw(70.0, TimeAnchorType.STOPPAGE_END),
        ],
    )

    pairs = [(a.type, a.video_time_sec) for a in detailed.anchors]
    assert pairs == [
        (TimeAnchorType.STOPPAGE_START, 40.0),
        (TimeAnchorType.STOPPAGE_END, 70.0),
    ]
    assert detailed.anchors[0].stoppage_reason == StoppageReason.TIMEOUT


@pytest.mark.parametrize("reason", [*CLOCK_STOPPING, None])
def test_reconciler_keeps_clock_stopping_and_unknown_reasons(
    tmp_path: Path, reason: StoppageReason | None
) -> None:
    detailed = _reconcile(
        tmp_path,
        [
            _raw(10.0, TimeAnchorType.STOPPAGE_START, reason),
            _raw(30.0, TimeAnchorType.STOPPAGE_END),
        ],
    )

    assert [a.type for a in detailed.anchors] == [
        TimeAnchorType.STOPPAGE_START,
        TimeAnchorType.STOPPAGE_END,
    ]
    assert detailed.anchors[0].stoppage_reason == reason
    assert not any(STOPPAGE_REASON_NOT_CLOCK_STOPPING in w for w in detailed.warnings)


@pytest.mark.parametrize(
    "anchor_type",
    [TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END, TimeAnchorType.STOPPAGE_END],
)
def test_reconciler_never_filters_other_anchor_types(
    tmp_path: Path, anchor_type: TimeAnchorType
) -> None:
    detailed = _reconcile(tmp_path, [_raw(50.0, anchor_type, StoppageReason.EXCLUSION)])

    assert detailed.decisions[0].kind != AnchorDecisionKind.IGNORED_NON_CLOCK_STOPPING
    assert not any(STOPPAGE_REASON_NOT_CLOCK_STOPPING in w for w in detailed.warnings)


def test_reconciler_without_a_rule_keeps_non_clock_stopping_starts(tmp_path: Path) -> None:
    detailed = _reconcile(
        tmp_path,
        [
            _raw(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.EXCLUSION),
            _raw(30.0, TimeAnchorType.STOPPAGE_END),
        ],
        rule=None,
    )

    assert detailed.anchors[0].type == TimeAnchorType.STOPPAGE_START
    assert detailed.anchors[0].stoppage_reason == StoppageReason.EXCLUSION


def test_merged_overlapping_starts_keep_the_known_reason(tmp_path: Path) -> None:
    first = _chunk(tmp_path, 0, 0.0, 120.0)
    second = _chunk(tmp_path, 1, 100.0, 220.0)
    results = [
        (
            first,
            Pass1ChunkResult(
                time_anchors=[
                    _raw(110.0, TimeAnchorType.STOPPAGE_START, StoppageReason.PENALTY, 0.7),
                    _raw(118.0, TimeAnchorType.STOPPAGE_END, None, 0.7),
                ]
            ),
        ),
        (
            second,
            Pass1ChunkResult(
                time_anchors=[
                    _raw(10.5, TimeAnchorType.STOPPAGE_START, None, 0.95),
                    _raw(18.0, TimeAnchorType.STOPPAGE_END, None, 0.95),
                ]
            ),
        ),
    ]

    detailed = AnchorReconciler(merge_window_sec=3.0).reconcile_detailed(
        results, total_duration_sec=220.0, stoppage_clock_rule=RULE
    )

    starts = [a for a in detailed.anchors if a.type == TimeAnchorType.STOPPAGE_START]
    assert len(starts) == 1
    assert starts[0].video_time_sec == pytest.approx(110.5)
    assert starts[0].stoppage_reason == StoppageReason.PENALTY


def test_cross_chunk_deduplicated_start_keeps_the_known_reason(tmp_path: Path) -> None:
    first = _chunk(tmp_path, 0, 0.0, 120.0)
    second = _chunk(tmp_path, 1, 100.0, 220.0)
    results = [
        (
            first,
            Pass1ChunkResult(
                time_anchors=[_raw(115.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL, 0.6)]
            ),
        ),
        (
            second,
            Pass1ChunkResult(
                time_anchors=[
                    _raw(16.0, TimeAnchorType.STOPPAGE_START, None, 0.9),
                    _raw(40.0, TimeAnchorType.STOPPAGE_END, None, 0.9),
                ]
            ),
        ),
    ]

    detailed = AnchorReconciler(merge_window_sec=3.0).reconcile_detailed(
        results, total_duration_sec=220.0, stoppage_clock_rule=RULE
    )

    starts = [a for a in detailed.anchors if a.type == TimeAnchorType.STOPPAGE_START]
    assert len(starts) == 1
    assert starts[0].stoppage_reason == StoppageReason.GOAL


# ------------------------------------------------------------------ verifier application


def _verdict_model(**overrides: Any) -> VerifierVerdict:
    return VerifierVerdict.model_validate(_verdict(1, **overrides))


@pytest.mark.parametrize("reason", NON_CLOCK_STOPPING)
def test_keep_with_a_non_clock_stopping_reason_drops_the_stoppage_start(
    reason: StoppageReason,
) -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL)

    kept, warning = apply_anchor_verdict(
        anchor, _verdict_model(stoppage_reason=reason.value), None, RULE
    )

    assert kept is None
    assert warning is not None
    assert STOPPAGE_REASON_NOT_CLOCK_STOPPING in warning
    assert reason.value in warning


def test_relabel_with_a_non_clock_stopping_reason_also_drops_the_stoppage_start() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START)
    verdict = _verdict_model(verdict="relabel", stoppage_reason="corner_throw")

    kept, warning = apply_anchor_verdict(anchor, verdict, None, RULE)

    assert kept is None
    assert warning is not None
    assert STOPPAGE_REASON_NOT_CLOCK_STOPPING in warning


def test_keep_with_a_clock_stopping_reason_updates_the_anchor_reason() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL)

    kept, warning = apply_anchor_verdict(
        anchor, _verdict_model(stoppage_reason="timeout"), None, RULE
    )

    assert kept is anchor
    assert warning is None
    assert anchor.verified is True
    assert anchor.stoppage_reason == StoppageReason.TIMEOUT


def test_keep_without_a_reason_keeps_the_pass1_reason() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.PENALTY)

    kept, _ = apply_anchor_verdict(anchor, _verdict_model(), None, RULE)

    assert kept is anchor
    assert anchor.stoppage_reason == StoppageReason.PENALTY


def test_without_a_rule_the_verdict_reason_changes_nothing() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL)

    kept, warning = apply_anchor_verdict(anchor, _verdict_model(stoppage_reason="exclusion"))

    assert kept is anchor
    assert warning is None
    assert anchor.stoppage_reason == StoppageReason.GOAL


def test_other_anchor_types_ignore_a_non_clock_stopping_reason() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_END)
    verdict = _verdict_model(verdict="retime", retime_offset_sec=4.0, stoppage_reason="exclusion")

    kept, _ = apply_anchor_verdict(anchor, verdict, RetimeBounds(30.0), RULE)

    assert kept is anchor
    assert anchor.video_time_sec == pytest.approx(14.0)
    assert anchor.stoppage_reason is None


def test_a_drop_verdict_still_drops_with_its_own_warning() -> None:
    anchor = _anchor(10.0, TimeAnchorType.STOPPAGE_START)

    kept, warning = apply_anchor_verdict(
        anchor, _verdict_model(verdict="drop", stoppage_reason="free_throw"), None, RULE
    )

    assert kept is None
    assert warning is not None
    assert warning.startswith("Verifier dropped anchor")


def test_verifier_drops_a_kept_non_clock_stopping_start_and_prunes_its_end(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    start = _anchor(60.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL)
    end = _anchor(80.0, TimeAnchorType.STOPPAGE_END)

    def responder(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        return [
            _verdict(item_id, stoppage_reason="exclusion" if item_id == 1 else None)
            for item_id in ids
        ]

    verifier, models, _ = _verifier(responder)
    result = verifier.verify(
        sample_context, [], [start, end], mezzanine_path=tmp_path / "m.mp4", work_dir=tmp_path
    )

    assert result.anchors == []
    assert any(STOPPAGE_REASON_NOT_CLOCK_STOPPING in w for w in result.warnings)
    assert any("Removed orphan StoppageEnd at 80.0s" in w for w in result.warnings)
    records = {record.item_id: record for record in result.verdicts}
    assert records[1].stoppage_reason == StoppageReason.EXCLUSION
    assert records[1].verdict == VerdictKind.KEEP
    assert records[1].survived is False
    assert records[2].survived is False
    headers = [c for c in models.requests[0] if isinstance(c, str) and c.startswith("Clip ")]
    assert "Pass 1 claimed stoppage reason `goal`" in headers[0]
    assert "stoppage_reason" not in headers[1]


def test_verifier_records_the_verified_clock_stopping_reason(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    start = _anchor(60.0, TimeAnchorType.STOPPAGE_START)
    end = _anchor(80.0, TimeAnchorType.STOPPAGE_END)

    def responder(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        return [
            _verdict(item_id, stoppage_reason="penalty" if item_id == 1 else None)
            for item_id in ids
        ]

    verifier, _, _ = _verifier(responder)
    result = verifier.verify(
        sample_context, [], [start, end], mezzanine_path=tmp_path / "m.mp4", work_dir=tmp_path
    )

    assert result.anchors == [start, end]
    assert start.stoppage_reason == StoppageReason.PENALTY


# ------------------------------------------------------------------ clip window and budget


def test_stoppage_start_clip_runs_two_seconds_before_and_eight_after() -> None:
    window = PROFILE.verifier_anchor_window(TimeAnchorType.STOPPAGE_START)

    assert window == ClipWindow(2.0, 8.0)
    assert window.pre_sec + window.post_sec == pytest.approx(10.0)


def test_neutral_profile_keeps_the_generic_stoppage_start_clip() -> None:
    window = DefaultProfile().verifier_anchor_window(TimeAnchorType.STOPPAGE_START)

    assert window == DEFAULT_ANCHOR_CLIP_WINDOW


def test_clip_budget_reports_the_stoppage_start_delta(caplog: pytest.LogCaptureFixture) -> None:
    anchors = [
        _anchor(100.0, TimeAnchorType.STOPPAGE_START),
        _anchor(130.0, TimeAnchorType.STOPPAGE_END),
        _anchor(200.0, TimeAnchorType.STOPPAGE_START),
        _anchor(230.0, TimeAnchorType.STOPPAGE_END),
    ]

    estimate = estimate_clip_budget(
        PROFILE,
        [],
        anchors,
        max_candidates=50,
        batch_size=4,
        model_name="unpriced-model",
        pricing_table={},
    )

    delta = estimate.anchor_delta(TimeAnchorType.STOPPAGE_START)
    assert delta is not None
    assert delta.clip_count == 2
    assert delta.extra_sec_per_clip == pytest.approx(5.0)
    assert delta.extra_clip_sec == pytest.approx(10.0)
    assert estimate.clip_sec == pytest.approx(2 * 10.0 + 2 * 18.0)
    assert estimate.anchor_delta(TimeAnchorType.PERIOD_END) is None
    description = estimate.describe(None)
    assert "StoppageStart 2 x +5.0s = +10.0s" in description
    assert "StoppageEnd 2 x +13.0s = +26.0s" in description


def test_clip_budget_has_no_anchor_deltas_with_generic_windows() -> None:
    estimate = estimate_clip_budget(
        DefaultProfile(),
        [],
        [_anchor(100.0, TimeAnchorType.STOPPAGE_START)],
        max_candidates=50,
        batch_size=4,
        model_name="unpriced-model",
        pricing_table={},
    )

    assert estimate.anchor_deltas == ()
    assert "Anchor window deltas" not in estimate.describe(None)


# ------------------------------------------------------------------ debug artifacts


def test_recorder_writes_the_reason_of_every_anchor_and_verdict(tmp_path: Path) -> None:
    detailed = _reconcile(
        tmp_path,
        [
            _raw(10.0, TimeAnchorType.STOPPAGE_START, StoppageReason.EXCLUSION),
            _raw(40.0, TimeAnchorType.STOPPAGE_START, StoppageReason.TIMEOUT),
            _raw(70.0, TimeAnchorType.STOPPAGE_END),
        ],
    )
    recorder = ReplayRecorder(tmp_path / "debug", UUID(int=1))

    recorder.record_anchor_reconciliation(detailed)

    bundle = load_replay_bundle(tmp_path / "debug")
    artifact = bundle.anchor_reconciliation
    assert artifact is not None
    assert [item.stoppage_reason for item in artifact.inputs] == [
        StoppageReason.EXCLUSION,
        StoppageReason.TIMEOUT,
        None,
    ]
    assert [item.stoppage_reason for item in artifact.outputs] == [StoppageReason.TIMEOUT, None]
    assert artifact.decisions[0].decision == AnchorDecisionKind.IGNORED_NON_CLOCK_STOPPING
    raw = json.loads((tmp_path / "debug" / "pass1" / "anchor_reconciliation.json").read_text())
    assert raw["inputs"][0]["stoppageReason"] == "exclusion"


def test_recorded_verdicts_keep_the_verifier_reason(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    start = _anchor(60.0, TimeAnchorType.STOPPAGE_START)

    def responder(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
        return [_verdict(item_id, stoppage_reason="technical") for item_id in ids]

    verifier, _, _ = _verifier(responder)
    result = verifier.verify(
        sample_context, [], [start], mezzanine_path=tmp_path / "m.mp4", work_dir=tmp_path
    )
    recorder = ReplayRecorder(tmp_path / "debug", UUID(int=1))

    recorder.record_verification([], [start], result, True, "model")

    verdicts = load_replay_bundle(tmp_path / "debug").verdicts
    assert verdicts is not None
    assert verdicts.verdicts[0].stoppage_reason == StoppageReason.TECHNICAL


def test_pre_211_artifacts_load_without_a_stoppage_reason() -> None:
    job = str(UUID(int=1))
    anchor_record = {
        "inputId": 1,
        "rawAnchorId": "raw",
        "chunkIndex": 0,
        "anchorIndex": 0,
        "offsetSec": 1.0,
        "videoTimeSec": 1.0,
        "periodNumber": 1,
        "type": "StoppageStart",
        "confidence": 0.9,
    }
    reconciliation = AnchorReconciliationArtifact.model_validate(
        {"jobId": job, "inputs": [anchor_record]}
    )
    output = AnchorOutputRecord.model_validate(
        {
            "anchorId": "a1",
            "videoTimeSec": 1.0,
            "periodNumber": 1,
            "type": "StoppageStart",
            "confidence": 0.9,
            "needsReview": False,
        }
    )
    verdict = VerdictArtifactRecord.model_validate(
        {
            "itemId": 1,
            "itemKind": "anchor",
            "videoTimeSec": 1.0,
            "periodNumber": 1,
            "label": "StoppageStart",
            "clipStartSec": 0.0,
            "clipEndSec": 6.0,
            "fps": 4,
            "status": "verdict",
            "survived": True,
        }
    )
    chunk = Pass1ChunkRawArtifact.model_validate(
        {
            "jobId": job,
            "chunkIndex": 0,
            "startSec": 0.0,
            "endSec": 60.0,
            "response": {
                "period_events": [],
                "time_anchors": [
                    {"time_sec": 1.0, "period_number": 1, "type": "StoppageStart", "confidence": 1}
                ],
            },
        }
    )

    assert reconciliation.inputs[0].stoppage_reason is None
    assert output.stoppage_reason is None
    assert verdict.stoppage_reason is None
    assert chunk.response.time_anchors[0].stoppage_reason is None


def test_artifacts_round_trip_the_stoppage_reason() -> None:
    record = AnchorInputRecord(
        input_id=1,
        raw_anchor_id="raw",
        chunk_index=0,
        anchor_index=0,
        offset_sec=1.0,
        video_time_sec=1.0,
        period_number=1,
        type=TimeAnchorType.STOPPAGE_START,
        confidence=0.9,
        stoppage_reason=StoppageReason.PENALTY,
    )
    verdicts = VerdictsArtifact(job_id=UUID(int=1), verifier_enabled=True)

    payload = record.model_dump(mode="json", by_alias=True)
    restored = AnchorInputRecord.model_validate(payload)

    assert payload["stoppageReason"] == "penalty"
    assert restored.stoppage_reason == StoppageReason.PENALTY
    assert verdicts.verdicts == []


def test_redacted_chunk_artifact_keeps_the_raw_reason(tmp_path: Path) -> None:
    result = Pass1ChunkResult(
        time_anchors=[_raw(4.0, TimeAnchorType.STOPPAGE_START, StoppageReason.GOAL)]
    )
    recorder = ReplayRecorder(tmp_path, UUID(int=1))

    recorder.record_pass1_chunks([(_chunk(tmp_path), result)], lambda _: Pass1RequestInfo())

    chunks = load_replay_bundle(tmp_path).chunks
    assert chunks[0].response.time_anchors[0].stoppage_reason == StoppageReason.GOAL


# ------------------------------------------------------------------ goal-stoppage cross-check

_GOAL_SEC = 60.0
_START_SEC = 60.5
_END_SEC = 85.0


def _stoppage_record(
    label: str,
    time_sec: float,
    reason: StoppageReason | None = None,
    verdict: VerdictKind = VerdictKind.KEEP,
) -> VerdictRecord:
    return VerdictRecord(
        item_id=1,
        is_anchor=True,
        video_time_sec=time_sec,
        period_number=1,
        label=label,
        clip_start_sec=time_sec - 2.0,
        clip_end_sec=time_sec + 8.0,
        fps=4,
        status=VerdictStatus.VERDICT,
        verdict=verdict,
        confidence=0.95,
        stoppage_reason=reason,
    )


def _kept_stoppage_records(reason: StoppageReason | None) -> list[VerdictRecord]:
    return [
        _stoppage_record("StoppageStart", _START_SEC, reason),
        _stoppage_record("StoppageEnd", _END_SEC),
    ]


def _stoppage_artifact(reason: StoppageReason | None) -> VerdictsArtifact:
    return _artifact_of(_kept_stoppage_records(reason))


def _artifact_of(records: list[VerdictRecord]) -> VerdictsArtifact:
    artifact_records = [
        VerdictArtifactRecord(
            item_id=record.item_id,
            item_kind="anchor",
            video_time_sec=record.video_time_sec,
            period_number=record.period_number,
            label=record.label,
            clip_start_sec=record.clip_start_sec,
            clip_end_sec=record.clip_end_sec,
            fps=record.fps,
            status=record.status,
            verdict=record.verdict,
            confidence=record.confidence,
            stoppage_reason=record.stoppage_reason,
            survived=True,
        )
        for record in records
    ]
    return VerdictsArtifact.model_validate(
        {"jobId": str(UUID(int=1)), "verifierEnabled": True, "verdicts": artifact_records}
    )


def _goal() -> Pass1EventCandidate:
    return make_candidate(make_context(), "Goal", is_positive=False, time_sec=_GOAL_SEC)


def test_kept_non_clock_stopping_start_rejects_its_goal_in_the_pipeline() -> None:
    goal = _goal()
    judgements = judgements_from_records(_kept_stoppage_records(StoppageReason.EXCLUSION), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert judgements[0].rejected is True
    assert judgements[1].rejected is False
    assert check.dropped == [goal]
    assert any(GOAL_WITHOUT_STOPPAGE_REASON in warning for warning in check.warnings)


def test_kept_non_clock_stopping_start_rejects_its_goal_in_the_replay() -> None:
    goal = _goal()
    judgements = artifact_judgements(_stoppage_artifact(StoppageReason.EXCLUSION), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert judgements[0].rejected is True
    assert check.dropped == [goal]
    assert any(GOAL_WITHOUT_STOPPAGE_REASON in warning for warning in check.warnings)


@pytest.mark.parametrize("reason", [StoppageReason.GOAL, None])
def test_kept_clock_stopping_or_unknown_reason_never_rejects_the_goal(
    reason: StoppageReason | None,
) -> None:
    goal = _goal()
    live = judgements_from_records(_kept_stoppage_records(reason), RULE)
    replayed = artifact_judgements(_stoppage_artifact(reason), RULE)

    check = cross_check_goal_stoppages([goal], live, PROFILE)

    assert [j.rejected for j in live] == [False, False]
    assert [j.rejected for j in replayed] == [False, False]
    assert check.events == [goal]
    assert check.decisions == []


def test_without_a_rule_a_non_clock_stopping_reason_never_rejects() -> None:
    records = _kept_stoppage_records(StoppageReason.EXCLUSION)

    assert [j.rejected for j in judgements_from_records(records)] == [False, False]
    assert [
        j.rejected for j in artifact_judgements(_stoppage_artifact(StoppageReason.EXCLUSION))
    ] == [False, False]


@pytest.mark.parametrize(
    ("anchor_type", "reason", "rule", "expected"),
    [
        (TimeAnchorType.STOPPAGE_START, StoppageReason.EXCLUSION, RULE, True),
        (TimeAnchorType.STOPPAGE_START, "free_throw", RULE, True),
        (TimeAnchorType.STOPPAGE_START, StoppageReason.TECHNICAL, RULE, False),
        (TimeAnchorType.STOPPAGE_START, None, RULE, False),
        (TimeAnchorType.STOPPAGE_START, StoppageReason.EXCLUSION, None, False),
        (TimeAnchorType.STOPPAGE_END, StoppageReason.EXCLUSION, RULE, False),
    ],
)
def test_is_stoppage_reason_rejected(
    anchor_type: TimeAnchorType,
    reason: StoppageReason | str | None,
    rule: StoppageClockRule | None,
    expected: bool,
) -> None:
    assert is_stoppage_reason_rejected(anchor_type, reason, rule) is expected


def test_draft_warning_replay_rejects_a_non_clock_stopping_start() -> None:
    draft = {
        "videoMetadata": {"durationSec": 600.0},
        "events": [
            {
                "id": str(UUID(int=7)),
                "eventDefinitionId": str(wp.GOAL_CONCEDED),
                "promptCode": "EVT",
                "eventName": "Goal",
                "isPositive": False,
                "videoTimeSec": _GOAL_SEC,
                "periodNumber": 1,
                "eventConfidence": 0.95,
                "needsReview": False,
                "reviewReasons": [],
            }
        ],
        "timeAnchors": [],
        "diagnostics": {
            "warnings": [
                f"{STOPPAGE_REASON_NOT_CLOCK_STOPPING}: dropped StoppageStart at {_START_SEC}s; "
                "the verifier heard a 'exclusion' whistle, which never stops the clock."
            ]
        },
    }

    replay = replay_goal_stoppages(draft, PROFILE)

    assert replay.source == SOURCE_DRAFT_WARNINGS
    assert replay.draft["events"] == []
    assert [(goal.video_time_sec, goal.action) for goal in replay.goals] == [
        (pytest.approx(_GOAL_SEC), "dropped")
    ]


_EXCLUSION_START_SEC = 59.5


def _exclusion_then_goal_stoppage(end_verdict: VerdictKind) -> list[VerdictRecord]:
    return [
        _stoppage_record("StoppageStart", _EXCLUSION_START_SEC, StoppageReason.EXCLUSION),
        _stoppage_record("StoppageStart", _START_SEC, StoppageReason.GOAL),
        _stoppage_record("StoppageEnd", _END_SEC, verdict=end_verdict),
    ]


def test_rejected_exclusion_start_before_a_confirmed_goal_stoppage_keeps_the_goal() -> None:
    goal = _goal()
    judgements = judgements_from_records(_exclusion_then_goal_stoppage(VerdictKind.KEEP), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert judgements[0].rejected is True
    assert check.events == [goal]
    assert check.decisions == []


def test_rejected_end_of_the_confirmed_goal_stoppage_still_drops_the_goal() -> None:
    goal = _goal()
    judgements = judgements_from_records(_exclusion_then_goal_stoppage(VerdictKind.DROP), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.dropped == [goal]
    assert check.decisions[0].rejected.anchor_type == TimeAnchorType.STOPPAGE_END
    assert check.decisions[0].rejected.video_time_sec == pytest.approx(_END_SEC)


def test_rejected_exclusion_start_alone_drops_the_goal() -> None:
    goal = _goal()
    records = [
        _stoppage_record("StoppageStart", _EXCLUSION_START_SEC, StoppageReason.EXCLUSION),
        _stoppage_record("StoppageEnd", _END_SEC),
    ]

    check = cross_check_goal_stoppages([goal], judgements_from_records(records, RULE), PROFILE)

    assert check.dropped == [goal]
    assert check.decisions[0].rejected.video_time_sec == pytest.approx(_EXCLUSION_START_SEC)
    assert any(GOAL_WITHOUT_STOPPAGE_REASON in warning for warning in check.warnings)


def _budget_draft(warnings: list[str]) -> dict[str, Any]:
    return {
        "videoMetadata": {"durationSec": 600.0},
        "events": [],
        "timeAnchors": [],
        "diagnostics": {"warnings": warnings},
    }


def test_replay_clip_budget_counts_reason_dropped_starts() -> None:
    warning = (
        f"{STOPPAGE_REASON_NOT_CLOCK_STOPPING}: dropped StoppageStart at {_START_SEC}s; the "
        "verifier heard a 'exclusion' whistle, which never stops the clock."
    )

    estimate, _ = replay_clip_budget(_budget_draft([warning]), PROFILE)

    assert estimate.anchor_count == 1
    assert estimate.clip_sec == pytest.approx(10.0)
    delta = estimate.anchor_delta(TimeAnchorType.STOPPAGE_START)
    assert delta is not None
    assert delta.clip_count == 1
    assert delta.extra_clip_sec == pytest.approx(5.0)


def test_replay_clip_budget_ignores_pass1_reason_filtering() -> None:
    # Pass 1 drops happen before verification: such starts never reached the verifier.
    warning = (
        f"Ignored Pass 1 StoppageStart at {_START_SEC}s in chunk 0: "
        f"{STOPPAGE_REASON_NOT_CLOCK_STOPPING}: stoppage reason 'exclusion' never stops the clock."
    )

    estimate, _ = replay_clip_budget(_budget_draft([warning]), PROFILE)

    assert estimate.anchor_count == 0


_INNER_EXCLUSION_SEC = 65.0


def _goal_stoppage_with_inner_start(
    end_verdict: VerdictKind,
    inner_reason: StoppageReason | None = StoppageReason.EXCLUSION,
    inner_verdict: VerdictKind = VerdictKind.KEEP,
) -> list[VerdictRecord]:
    """Confirmed goal start, a start inside the goal's stoppage, then the stoppage end."""
    return [
        _stoppage_record("StoppageStart", _START_SEC, StoppageReason.GOAL),
        _stoppage_record(
            "StoppageStart", _INNER_EXCLUSION_SEC, inner_reason, verdict=inner_verdict
        ),
        _stoppage_record("StoppageEnd", _END_SEC, verdict=end_verdict),
    ]


def test_non_clock_stopping_start_inside_the_goal_stoppage_does_not_hide_a_rejected_end() -> None:
    goal = _goal()
    judgements = judgements_from_records(_goal_stoppage_with_inner_start(VerdictKind.DROP), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert judgements[1].never_stops_clock is True
    assert check.dropped == [goal]
    assert check.decisions[0].rejected.anchor_type == TimeAnchorType.STOPPAGE_END
    assert check.decisions[0].rejected.video_time_sec == pytest.approx(_END_SEC)


def test_replay_pairs_the_goal_start_with_the_end_past_a_non_clock_stopping_start() -> None:
    goal = _goal()
    artifact = _artifact_of(_goal_stoppage_with_inner_start(VerdictKind.DROP))

    check = cross_check_goal_stoppages([goal], artifact_judgements(artifact, RULE), PROFILE)

    assert check.dropped == [goal]
    assert check.decisions[0].rejected.video_time_sec == pytest.approx(_END_SEC)


def test_non_clock_stopping_start_inside_a_confirmed_goal_stoppage_keeps_the_goal() -> None:
    goal = _goal()
    judgements = judgements_from_records(_goal_stoppage_with_inner_start(VerdictKind.KEEP), RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.events == [goal]
    assert check.decisions == []


def test_a_dropped_clock_stopping_start_stays_a_pairing_barrier() -> None:
    # A plain drop may be a real stoppage Pass 1 mistimed, so a later end never crosses it.
    goal = _goal()
    records = _goal_stoppage_with_inner_start(
        VerdictKind.DROP, StoppageReason.TIMEOUT, inner_verdict=VerdictKind.DROP
    )
    judgements = judgements_from_records(records, RULE)

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert judgements[1].never_stops_clock is False
    assert check.events == [goal]
    assert check.decisions == []


def test_draft_warning_marks_the_reason_dropped_start_as_never_stopping_the_clock() -> None:
    draft = _budget_draft(
        [
            f"{STOPPAGE_REASON_NOT_CLOCK_STOPPING}: dropped StoppageStart at "
            f"{_INNER_EXCLUSION_SEC}s; the verifier heard a 'exclusion' whistle, which never "
            "stops the clock."
        ]
    )

    judgements = draft_judgements(draft, 1.0)

    assert len(judgements) == 1
    assert judgements[0].never_stops_clock is True
    assert judgements[0].rejected is True
