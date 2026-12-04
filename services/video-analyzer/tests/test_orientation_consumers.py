"""Consumers of the match orientation: verifier prompt, Pass 2 side gate, pipeline, replay."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.support import (
    CODE_GOAL,
    CODE_GOAL_CONCEDED,
    SAMPLE_SNAPSHOT_PATH,
    make_candidate,
    make_context,
)
from tests.test_orchestrator_and_api import MockFFmpegClient, _orchestrator_with
from tests.test_replay_artifacts import _deterministic_draft_bytes, named_request  # noqa: F401
from tests.test_verifier import _event, _run, _verifier
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.orientation_replay import (
    hinted_orientation,
    oracle_period1_defended_side,
    replay_orientation,
)
from video_analyzer.eval.schema import parse_labels
from video_analyzer.media.ffmpeg_client import PASS1_MEZZANINE_FILENAME, VideoChunk
from video_analyzer.pass1.gemini_client import BasePass1Analyzer
from video_analyzer.pass1.models import Pass1ChunkResult, Pass1RawAnchor, Pass1RawEvent
from video_analyzer.pass2.failure_reasons import REVIEW_OPPONENT_GOALKEEPER_SIDE
from video_analyzer.pass2.lineup_matcher import LineupMatcher
from video_analyzer.pipeline.orientation import ORIENTATION_UNRESOLVED
from video_analyzer.pipeline.polarity_repair import POLARITY_REPAIRED_REASON
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import AnalyzeJobRequest, RuntimeHints
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.prompt import ClipDescriptor, build_clip_header

GOAL_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57"
GOAL_CONCEDED_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f72"
MISSED_SHOT_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70"


# ------------------------------------------------------------------ verifier prompt


def _descriptor(**overrides: Any) -> ClipDescriptor:
    values: dict[str, Any] = {
        "item_id": 3,
        "is_anchor": False,
        "label": "`EVT_10_ASV_POS` (Save, POSITIVE)",
        "period_number": 3,
        "candidate_offset_sec": 4.0,
        "clip_duration_sec": 7.0,
    }
    values.update(overrides)
    return ClipDescriptor(**values)


def test_verifier_header_snapshot_states_the_resolved_side_of_the_period() -> None:
    header = build_clip_header(_descriptor(resolved_defended_side="right"))

    assert header == (
        "Clip 3 (7.0s long): candidate EVENT `EVT_10_ASV_POS` (Save, POSITIVE), period 3, "
        "claimed at 4.0s into this clip. No relabel targets are allowed for this clip (use "
        "keep or drop). Resolved match orientation: in period 3 the tracked team defends the "
        "RIGHT goal and attacks the LEFT goal."
    )


def test_verifier_header_states_no_side_when_unresolved() -> None:
    header = build_clip_header(_descriptor())

    assert header == (
        "Clip 3 (7.0s long): candidate EVENT `EVT_10_ASV_POS` (Save, POSITIVE), period 3, "
        "claimed at 4.0s into this clip. No relabel targets are allowed for this clip (use "
        "keep or drop)."
    )


def test_verifier_prompt_uses_the_orientation_period_and_side(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    event = _event(sample_context, "Save", 1300.0)
    event.tracked_attack_direction = "right"  # per-chunk Pass 1 value (wrong after half-time)
    event.orientation_period_number = 3
    event.orientation_defended_side = "right"
    verifier, models, _ = _verifier()

    _run(verifier, sample_context, [event], tmp_path=tmp_path)

    header = next(c for c in models.requests[0] if isinstance(c, str) and c.startswith("Clip "))
    assert "period 3" in header
    assert "defends the RIGHT goal and attacks the LEFT goal" in header
    assert "Pass 1 reported" not in header


# ------------------------------------------------------------------ Pass 2 side gate


def _side_gate_blocks(context: AnalysisContext, defended: str | None) -> bool:
    save = make_candidate(context, "Save", pool_zone_hint="right_goal", attack_direction="left")
    save.orientation_defended_side = defended  # type: ignore[assignment]
    outcomes = LineupMatcher._evaluate_gates(save, context, None)
    return outcomes[REVIEW_OPPONENT_GOALKEEPER_SIDE]


def test_side_gate_uses_the_resolved_orientation_over_pass1() -> None:
    # Pass 1 says the tracked team attacks LEFT (save on the right is fine), but the resolved
    # orientation says it defends LEFT, so a save at the right goal is the opponent keeper's.
    assert _side_gate_blocks(make_context(), "left") is True


def test_side_gate_keeps_pass1_behaviour_when_unresolved() -> None:
    assert _side_gate_blocks(make_context(), None) is False


# ------------------------------------------------------------------ pipeline


class _OrientationPass1(BasePass1Analyzer):
    """One period-1 start and a goal reported at the LEFT goal (into the defended goal)."""

    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        return Pass1ChunkResult(
            tracked_attack_direction="left",
            time_anchors=[
                Pass1RawAnchor(
                    time_sec=5.0, period_number=1, type=TimeAnchorType.PERIOD_START, confidence=0.95
                ),
                Pass1RawAnchor(
                    time_sec=220.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.95
                ),
            ],
            period_events=[
                Pass1RawEvent(
                    time_sec=45.0,
                    prompt_code=CODE_GOAL,
                    period_number=1,
                    actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65],
                    pool_zone_hint="left_goal",
                    confidence=0.93,
                )
            ],
        )


class _CountingFFmpeg(MockFFmpegClient):
    def __init__(self) -> None:
        super().__init__()
        self.mezzanine_reads = 0

    def extract_window_frames(self, video_path, center_sec, **kwargs):
        if Path(video_path).name == PASS1_MEZZANINE_FILENAME:
            self.mezzanine_reads += 1
        return super().extract_window_frames(video_path, center_sec, **kwargs)

    def extract_frame_at(self, video_path, time_sec, frame_width, frame_height, **kwargs):
        self.mezzanine_reads += 1
        return super().extract_frame_at(video_path, time_sec, frame_width, frame_height)


def _with_hint(request: AnalyzeJobRequest, side: str | None) -> AnalyzeJobRequest:
    hints = request.runtime_hints.model_copy(update={"period1_defended_side": side})
    return request.model_copy(update={"runtime_hints": hints})


def test_pipeline_repairs_polarity_from_the_runtime_hint_without_reading_frames(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    ffmpeg = _CountingFFmpeg()
    orchestrator = _orchestrator_with(tmp_path, ffmpeg=ffmpeg, pass1=_OrientationPass1())

    draft = orchestrator.run(_with_hint(sample_job_request, "left"))

    orientation = draft.diagnostics.orientation
    assert orientation is not None
    assert orientation.source == "runtime_hint"
    assert orientation.defended_side_by_period["1"] == "left"
    assert [repair.action for repair in orientation.repairs] == ["relabel"]
    assert str(draft.events[0].event_definition_id) == GOAL_CONCEDED_ID
    assert POLARITY_REPAIRED_REASON in draft.events[0].review_reasons
    assert ffmpeg.mezzanine_reads == 0


def test_pipeline_without_hint_or_lineup_flags_side_dependent_events(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    orchestrator = _orchestrator_with(tmp_path, pass1=_OrientationPass1())

    draft = orchestrator.run(_with_hint(sample_job_request, None))

    orientation = draft.diagnostics.orientation
    assert orientation is not None
    assert orientation.source == "unresolved"
    assert str(draft.events[0].event_definition_id) == GOAL_ID  # today's behaviour kept
    assert ORIENTATION_UNRESOLVED in draft.events[0].review_reasons
    assert any(w.startswith(ORIENTATION_UNRESOLVED) for w in draft.diagnostics.warnings)


def test_draft_with_orientation_hint_is_byte_identical_with_and_without_debug_dir(
    named_request: AnalyzeJobRequest,  # noqa: F811 - fixture imported from the replay tests
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = _with_hint(named_request, "right")

    without = _deterministic_draft_bytes(request, tmp_path, monkeypatch, None)
    with_debug = _deterministic_draft_bytes(request, tmp_path, monkeypatch, tmp_path / "debug")

    assert with_debug == without


def test_cli_passes_the_period1_defended_side_hint() -> None:
    from video_analyzer.cli import build_parser

    args = build_parser().parse_args(
        [
            "analyze",
            "--video",
            "v.mp4",
            "--snapshot",
            "s.json",
            "--out",
            "o.json",
            "--period1-defended-side",
            "right",
        ]
    )

    assert args.period1_defended_side == "right"


def test_runtime_hints_default_to_no_orientation() -> None:
    assert RuntimeHints().period1_defended_side is None


# ------------------------------------------------------------------ offline replay


def _draft_event(
    definition_id: str, name: str, positive: bool, time_sec: float, zone: str, period: int
) -> dict[str, Any]:
    return {
        "id": f"evt-{time_sec}",
        "eventDefinitionId": definition_id,
        "promptCode": "",
        "eventName": name,
        "isPositive": positive,
        "isShot": False,
        "periodNumber": period,
        "videoTimeSec": time_sec,
        "poolZoneHint": zone,
        "actorBboxNormalized": [0.1, 0.1, 0.2, 0.2],
        "needsReview": False,
        "reviewReasons": [],
    }


def _replay_draft() -> dict[str, Any]:
    return {
        "videoMetadata": {"durationSec": 2400.0},
        "timeAnchors": [],
        "events": [
            _draft_event(GOAL_CONCEDED_ID, "Goal", False, 745.0, "tracked_goal", 2),  # e18
            _draft_event(GOAL_ID, "Goal", True, 745.0, "left_goal", 2),  # e19
            _draft_event(GOAL_ID, "Goal", True, 1931.5, "right_goal", 4),  # e52
            _draft_event(MISSED_SHOT_ID, "Missed Shot", False, 2333.5, "right_attack", 4),  # e65
        ],
        "diagnostics": {"warnings": []},
    }


def test_replay_applies_twins_relabels_and_drops_without_touching_the_input() -> None:
    draft = _replay_draft()
    profile = WaterPoloProfile()

    replay = replay_orientation(draft, profile, hinted_orientation(profile, "left"), 4)

    events = replay.draft["events"]
    assert [e["videoTimeSec"] for e in events] == [745.0, 1931.5]
    assert events[1]["eventDefinitionId"] == GOAL_CONCEDED_ID
    assert events[1]["isPositive"] is False
    assert events[1]["actorBboxNormalized"] is None
    assert events[0]["actorBboxNormalized"] == [0.1, 0.1, 0.2, 0.2]
    assert replay.relabelled == 1
    assert replay.dropped == 2
    assert len(draft["events"]) == 4
    assert replay.draft["diagnostics"]["orientation"]["source"] == "runtime_hint"


def _truth_payload(side: str | None) -> dict[str, Any]:
    return {
        "schemaVersion": "1.0-ground-truth",
        "videoFile": "match.mp4",
        "matchId": "9998b71d-b0fb-4764-a0e6-655256facaa1",
        "trackedTeamId": "22222222-2222-2222-1111-000000000001",
        "videoDurationSec": 2400.0,
        "periods": [
            {
                "periodNumber": 1,
                "whistleStartSec": 9.0,
                "clockStartFirstTouchSec": 16.0,
                "periodEndSec": 543.0,
                "trackedDefendedGoalSide": side,
            }
        ],
        "groundTruthTimeAnchors": [],
        "groundTruthEvents": [],
    }


def test_oracle_side_is_read_from_the_ground_truth() -> None:
    truth = parse_labels(json.dumps(_truth_payload("left")))

    assert oracle_period1_defended_side(truth) == "left"  # type: ignore[arg-type]


def test_oracle_side_requires_a_labelled_side() -> None:
    truth = parse_labels(json.dumps(_truth_payload(None)))

    with pytest.raises(ValueError, match="trackedDefendedGoalSide"):
        oracle_period1_defended_side(truth)  # type: ignore[arg-type]


def test_cli_replay_orientation_writes_the_repaired_draft(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(_replay_draft()), encoding="utf-8")
    labels_path = tmp_path / "labels.json"
    labels_path.write_text(json.dumps(_truth_payload("left")), encoding="utf-8")
    out_path = tmp_path / "out.json"

    status = cli_main(
        [
            "replay-orientation",
            "--draft",
            str(draft_path),
            "--labels",
            str(labels_path),
            "--oracle-orientation",
            "--draft-out",
            str(out_path),
            "--json-out",
            str(tmp_path / "summary.json"),
        ]
    )

    assert status == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert len(written["events"]) == 2
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["orientation"]["period1DefendedSide"] == "left"


def test_cli_replay_orientation_needs_labels_for_oracle_modes(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(_replay_draft()), encoding="utf-8")

    status = cli_main(
        [
            "replay-orientation",
            "--draft",
            str(draft_path),
            "--oracle-orientation",
            "--draft-out",
            str(tmp_path / "out.json"),
        ]
    )

    assert status == 2


def test_cli_replay_orientation_with_an_explicit_side(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(_replay_draft()), encoding="utf-8")
    out_path = tmp_path / "out.json"

    status = cli_main(
        [
            "replay-orientation",
            "--draft",
            str(draft_path),
            "--period1-defended-side",
            "right",
            "--draft-out",
            str(out_path),
        ]
    )

    assert status == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["diagnostics"]["orientation"]["period1DefendedSide"] == "right"


def _goal_only_draft() -> dict[str, Any]:
    """A draft whose only definition is the scored goal (no conceded-goal counterpart)."""
    scored = _draft_event(GOAL_ID, "Goal", True, 802.0, "left_goal", 2)
    scored["matchLineupId"] = "c62f7490-f902-4d81-9a48-9dfa76897821"
    scored["resolvedCapNumber"] = 9
    kept = _draft_event(GOAL_ID, "Goal", True, 694.0, "right_goal", 2)
    kept["matchLineupId"] = "d1aa26f5-2532-4b7a-9008-8792ed59b05e"
    return {"videoMetadata": {}, "timeAnchors": [], "events": [scored, kept]}


def test_replay_without_snapshot_cannot_relabel_to_a_missing_counterpart() -> None:
    profile = WaterPoloProfile()

    replay = replay_orientation(_goal_only_draft(), profile, hinted_orientation(profile, "left"), 4)

    assert replay.relabelled == 0
    assert "ORIENTATION_COUNTERPART_MISSING" in replay.draft["events"][0]["reviewReasons"]


def test_replay_with_the_snapshot_catalog_relabels_like_the_live_stage() -> None:
    profile = WaterPoloProfile()
    catalog = make_context().event_catalog

    replay = replay_orientation(
        _goal_only_draft(), profile, hinted_orientation(profile, "left"), 4, catalog
    )

    relabelled = replay.draft["events"][0]
    assert relabelled["eventDefinitionId"] == GOAL_CONCEDED_ID
    assert relabelled["promptCode"] == "EVT_18_GC_NEG"
    assert replay.relabelled == 1


def test_replay_clears_attribution_only_for_actor_changing_relabels() -> None:
    profile = WaterPoloProfile()
    catalog = make_context().event_catalog

    events = replay_orientation(
        _goal_only_draft(), profile, hinted_orientation(profile, "left"), 4, catalog
    ).draft["events"]

    assert events[0]["matchLineupId"] is None
    assert events[0]["resolvedCapNumber"] is None
    assert events[0]["candidateLineupIds"] == []
    assert events[1]["matchLineupId"] == "d1aa26f5-2532-4b7a-9008-8792ed59b05e"


def test_cli_replay_orientation_reads_the_snapshot_catalog(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(_goal_only_draft()), encoding="utf-8")
    out_path = tmp_path / "out.json"

    status = cli_main(
        [
            "replay-orientation",
            "--draft",
            str(draft_path),
            "--snapshot",
            str(SAMPLE_SNAPSHOT_PATH),
            "--period1-defended-side",
            "left",
            "--draft-out",
            str(out_path),
        ]
    )

    assert status == 0
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["events"][0]["eventDefinitionId"] == GOAL_CONCEDED_ID


def test_cli_replay_orientation_reports_an_unreadable_snapshot(tmp_path: Path) -> None:
    draft_path = tmp_path / "draft.json"
    draft_path.write_text(json.dumps(_goal_only_draft()), encoding="utf-8")
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text("{not json", encoding="utf-8")

    status = cli_main(
        [
            "replay-orientation",
            "--draft",
            str(draft_path),
            "--snapshot",
            str(snapshot_path),
            "--period1-defended-side",
            "left",
            "--draft-out",
            str(tmp_path / "out.json"),
        ]
    )

    assert status == 2


# ------------------------------------------------------------------ dead time before repair


class _GoalTwinsInStoppagePass1(BasePass1Analyzer):
    """A scored goal at the LEFT (defended) goal 2 s after a stoppage whistle, plus a conceded
    twin 0.5 s later. Only the scored goal is live: it gets the 6 s post-goal grace."""

    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        def anchor(time_sec: float, kind: TimeAnchorType) -> Pass1RawAnchor:
            return Pass1RawAnchor(time_sec=time_sec, period_number=1, type=kind, confidence=0.95)

        def goal(time_sec: float, code: str, zone: str) -> Pass1RawEvent:
            return Pass1RawEvent(
                time_sec=time_sec,
                prompt_code=code,
                period_number=1,
                pool_zone_hint=zone,
                confidence=0.93,
            )

        return Pass1ChunkResult(
            time_anchors=[
                anchor(5.0, TimeAnchorType.PERIOD_START),
                anchor(100.0, TimeAnchorType.STOPPAGE_START),
                anchor(130.0, TimeAnchorType.STOPPAGE_END),
                anchor(220.0, TimeAnchorType.PERIOD_END),
            ],
            period_events=[
                goal(102.0, CODE_GOAL, "left_goal"),
                goal(102.5, CODE_GOAL_CONCEDED, "tracked_goal"),
            ],
        )


def _with_conceded_goal_score(request: AnalyzeJobRequest, score: int) -> AnalyzeJobRequest:
    snapshot = request.match_snapshot
    definitions = [
        item.model_copy(update={"score": score}) if str(item.id) == GOAL_CONCEDED_ID else item
        for item in snapshot.event_definitions
    ]
    updated = snapshot.model_copy(update={"event_definitions": definitions})
    return request.model_copy(update={"match_snapshot": updated})


def test_score_zero_conceded_goal_twin_never_costs_the_live_goal(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    request = _with_conceded_goal_score(_with_hint(sample_job_request, "left"), 0)
    orchestrator = _orchestrator_with(tmp_path, pass1=_GoalTwinsInStoppagePass1())

    draft = orchestrator.run(request)

    # The conceded twin is dead time (1.5 s grace); the live scored goal survives the dead-time
    # filter on its verified label and is then relabelled to the conceded goal it really is.
    assert [event.video_time_sec for event in draft.events] == [102.0]
    assert str(draft.events[0].event_definition_id) == GOAL_CONCEDED_ID
