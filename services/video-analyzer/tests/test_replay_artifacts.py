"""Replayable Pass 1 / verifier / stage-flow debug artifacts and their loader."""

from __future__ import annotations

import itertools
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

from tests.support import CODE_GOAL, CODE_GOAL_CONCEDED, CODE_STEAL
from tests.test_orchestrator_and_api import MockFFmpegClient, _orchestrator_with
from tests.test_verifier import FakeModels
from video_analyzer.debug import ArtifactRedactor, ReplayBundleError, load_replay_bundle
from video_analyzer.debug.models import (
    ARTIFACT_SCHEMA_VERSION,
    chunk_raw_path,
    goal_links_path,
    merged_candidates_path,
    period_segmentation_path,
    stages_path,
    verdicts_path,
)
from video_analyzer.debug.recorder import ReplayRecorder
from video_analyzer.media.ffmpeg_client import FFmpegClient, VideoChunk
from video_analyzer.pass1.anchor_decisions import AnchorDecisionKind
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler
from video_analyzer.pass1.chunk_context import ChunkPeriodHint, Pass1ChunkContext
from video_analyzer.pass1.gemini_client import (
    BasePass1Analyzer,
    GeminiPass1Analyzer,
    Pass1RequestInfo,
)
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1RawAnchor,
    Pass1RawEvent,
)
from video_analyzer.pipeline.orchestrator import VideoAnalysisOrchestrator
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport import AnalysisContext
from video_analyzer.verifier import GeminiClipVerifier, VerificationResult

PLAYER_FIRST = "Ivanka"
PLAYER_LAST = "Petrenko"
GEMINI_SECRET = "gemini-secret-value-0123456789"
ROBOFLOW_SECRET = "roboflow-secret-value-9876543210"
FIXED_START_UTC = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
ARTIFACT_KINDS = (
    "pass1/chunk_000_raw.json",
    "pass1/chunk_001_raw.json",
    "pass1/merged_candidates.json",
    "pass1/anchor_reconciliation.json",
    "verifier/verdicts.json",
    "pipeline/period_segmentation.json",
    "pipeline/goal_links.json",
    "pipeline/stages.json",
)


# ----------------------------------------------------------------------------- fixtures


class _TwoChunkFFmpeg(MockFFmpegClient):
    """Two 130 s chunks overlapping by 20 s, plus the mezzanine the verifier needs."""

    def create_pass1_chunks(self, video_path, probe, output_dir, **kwargs):
        output_dir.mkdir(parents=True, exist_ok=True)
        FFmpegClient.mezzanine_path(output_dir).write_bytes(b"mezzanine")
        chunks = []
        for index, (start, end) in enumerate(((0.0, 130.0), (110.0, 240.0))):
            path = output_dir / f"chunk_{index}.mp4"
            path.write_bytes(b"mp4")
            chunks.append(VideoChunk(index=index, start_sec=start, end_sec=end, path=path))
        return chunks


def _anchor(time_sec: float, anchor_type: TimeAnchorType, confidence: float = 0.9):
    return Pass1RawAnchor(
        time_sec=time_sec,
        period_number=1,
        type=anchor_type,
        confidence=confidence,
        evidence=f"whistle near {PLAYER_FIRST} {PLAYER_LAST}",
    )


def _event(code: str, time_sec: float, acting_team: str, **kwargs: Any) -> Pass1RawEvent:
    return Pass1RawEvent(
        time_sec=time_sec,
        prompt_code=code,
        period_number=1,
        confidence=0.9,
        acting_team=acting_team,
        evidence=f"{PLAYER_LAST} shoots; key {GEMINI_SECRET}",
        **kwargs,
    )


_CHUNK_RESULTS: dict[int, Pass1ChunkResult] = {
    0: Pass1ChunkResult(
        tracked_attack_direction="left",
        time_anchors=[
            _anchor(5.0, TimeAnchorType.PERIOD_START, 0.95),
            _anchor(8.0, TimeAnchorType.PERIOD_START),
            _anchor(60.0, TimeAnchorType.STOPPAGE_START),
            _anchor(70.0, TimeAnchorType.STOPPAGE_END),
            _anchor(90.0, TimeAnchorType.STOPPAGE_START, 0.3),
            _anchor(500.0, TimeAnchorType.STOPPAGE_END),
        ],
        period_events=[
            _event(CODE_GOAL, 45.0, "tracked", actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
            _event(CODE_STEAL, 115.0, "unknown", pool_zone_hint="center"),
        ],
    ),
    1: Pass1ChunkResult(
        tracked_attack_direction="right",
        time_anchors=[
            _anchor(10.0, TimeAnchorType.STOPPAGE_END),
            _anchor(110.0, TimeAnchorType.PERIOD_END, 0.96),
            _anchor(118.0, TimeAnchorType.STOPPAGE_START),
        ],
        period_events=[
            _event(CODE_STEAL, 5.5, "unknown"),
            _event(CODE_GOAL_CONCEDED, 70.0, "opponent"),
        ],
    ),
}


class _ScriptedPass1(BasePass1Analyzer):
    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        return _CHUNK_RESULTS[chunk.index].model_copy(deep=True)


def _first_line_codes(contents: list[Any]) -> dict[int, str]:
    labels: dict[int, str] = {}
    for item in contents:
        if isinstance(item, str) and (match := re.match(r"Clip (\d+) ", item)):
            labels[int(match.group(1))] = item.split("\n", 1)[0]
    return labels


def _drop_steals(ids: list[int], contents: list[Any]) -> list[dict[str, Any]]:
    labels = _first_line_codes(contents)
    verdicts = []
    for item_id in ids:
        is_steal = CODE_STEAL in labels.get(item_id, "")
        verdicts.append(
            {
                "item_id": item_id,
                "verdict": "drop" if is_steal else "keep",
                "acting_team": "tracked",
                "is_live_play": True,
                "confidence": 0.8,
                "reason": f"{PLAYER_FIRST} {PLAYER_LAST} visible",
            }
        )
    return verdicts


def _orchestrator(tmp_path: Path) -> VideoAnalysisOrchestrator:
    ffmpeg = _TwoChunkFFmpeg()
    orchestrator = _orchestrator_with(
        tmp_path,
        ffmpeg=ffmpeg,
        pass1=_ScriptedPass1(),
        gemini_api_key=GEMINI_SECRET,
        roboflow_api_key=ROBOFLOW_SECRET,
    )
    orchestrator._verifier = GeminiClipVerifier(  # noqa: SLF001 - wire the stage directly
        api_key="test-key",
        ffmpeg_client=ffmpeg,  # type: ignore[arg-type]
        client=SimpleNamespace(models=FakeModels(_drop_steals)),
    )
    return orchestrator


@pytest.fixture
def named_request(sample_job_request: AnalyzeJobRequest) -> AnalyzeJobRequest:
    """Sample request with a real-looking first lineup name and a fixed video start."""
    snapshot = sample_job_request.match_snapshot
    lineup = list(snapshot.lineup)
    lineup[0] = lineup[0].model_copy(update={"first_name": PLAYER_FIRST, "last_name": PLAYER_LAST})
    return sample_job_request.model_copy(
        update={
            "video_start_utc": FIXED_START_UTC,
            "match_snapshot": snapshot.model_copy(update={"lineup": lineup}),
        }
    )


def _deterministic_draft_bytes(
    request: AnalyzeJobRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    debug_dir: Path | None,
) -> bytes:
    counter = itertools.count(1)
    for target in (
        "video_analyzer.pipeline.orchestrator.uuid4",
        "video_analyzer.pass1.models.uuid4",
    ):
        monkeypatch.setattr(target, lambda: UUID(int=next(counter)))
    draft = _orchestrator(tmp_path).run(request, debug_dir=debug_dir)
    payload = draft.model_dump(mode="json", by_alias=True)
    payload["diagnostics"].pop("timingsSec")
    return json.dumps(payload, sort_keys=True).encode("utf-8")


# ----------------------------------------------------------------------------- pipeline


def test_pipeline_writes_all_artifact_types_and_the_bundle_round_trips(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    for relative in ARTIFACT_KINDS:
        payload = json.loads((debug_dir / relative).read_text(encoding="utf-8"))
        assert payload["artifactSchemaVersion"] == ARTIFACT_SCHEMA_VERSION
        assert payload["jobId"] == str(named_request.job_id)
    bundle = load_replay_bundle(debug_dir)
    assert [chunk.chunk_index for chunk in bundle.chunks] == [0, 1]
    pairs = [(chunk_raw_path(debug_dir, c.chunk_index), c) for c in bundle.chunks]
    pairs += [
        (merged_candidates_path(debug_dir), bundle.merged_candidates),
        (debug_dir / "pass1/anchor_reconciliation.json", bundle.anchor_reconciliation),
        (verdicts_path(debug_dir), bundle.verdicts),
        (period_segmentation_path(debug_dir), bundle.period_segmentation),
        (goal_links_path(debug_dir), bundle.goal_links),
        (stages_path(debug_dir), bundle.stages),
    ]
    for path, artifact in pairs:
        assert artifact is not None
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        assert artifact.model_dump(mode="json", by_alias=True) == on_disk


def test_chunk_artifacts_keep_the_raw_payload_and_request_description(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    chunk = load_replay_bundle(debug_dir).chunks[1]
    assert (chunk.start_sec, chunk.end_sec) == (110.0, 240.0)
    assert chunk.response.tracked_attack_direction == "right"
    assert [event.acting_team for event in chunk.response.period_events] == [
        "unknown",
        "opponent",
    ]
    # The default analyzer interface describes nothing it does not know.
    assert chunk.model_name is None
    assert chunk.prompt_sha256 is None


def test_acting_team_attack_direction_and_merge_provenance_survive_dedup(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    merged = load_replay_bundle(debug_dir).merged_candidates
    assert merged is not None
    assert merged.raw_event_count == 4
    by_code = {record.prompt_code: record for record in merged.candidates}
    assert by_code[CODE_GOAL].acting_team == "tracked"
    assert by_code[CODE_GOAL].tracked_attack_direction == "left"
    assert by_code[CODE_GOAL].actor_bbox_normalized == [0.45, 0.35, 0.55, 0.65]
    assert by_code[CODE_GOAL_CONCEDED].acting_team == "opponent"
    assert by_code[CODE_GOAL_CONCEDED].tracked_attack_direction == "right"
    steal = by_code[CODE_STEAL]
    assert steal.acting_team == "unknown"
    assert steal.pool_zone_hint == "center"
    assert steal.source_chunks == [0, 1]
    assert {member.raw_event_id for member in steal.merged_from} == {
        "chunk000/event001",
        "chunk001/event000",
    }


def test_every_input_anchor_has_a_decision_with_time_type_and_reason(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    recon = load_replay_bundle(debug_dir).anchor_reconciliation
    assert recon is not None
    assert len(recon.decisions) == len(recon.inputs) == 9
    decided = {(d.type, d.video_time_sec): d.decision for d in recon.decisions}
    assert decided == {
        ("PeriodStart", 5.0): AnchorDecisionKind.KEPT,
        ("PeriodStart", 8.0): AnchorDecisionKind.COLLAPSED,
        ("StoppageStart", 60.0): AnchorDecisionKind.PAIRED,
        ("StoppageEnd", 70.0): AnchorDecisionKind.PAIRED,
        ("StoppageStart", 90.0): AnchorDecisionKind.IGNORED_LOW_CONFIDENCE,
        ("StoppageEnd", 240.0): AnchorDecisionKind.IGNORED_OUT_OF_RANGE,
        ("StoppageEnd", 120.0): AnchorDecisionKind.ORPHANED,
        ("PeriodEnd", 220.0): AnchorDecisionKind.KEPT,
        # Not discarded against the provisional period bounds; dropped as an unpaired start.
        ("StoppageStart", 228.0): AnchorDecisionKind.ORPHANED,
    }
    assert all(decision.reason for decision in recon.decisions)
    collapsed = next(d for d in recon.decisions if d.decision == AnchorDecisionKind.COLLAPSED)
    assert collapsed.anchor_id == "anchor001"
    assert [output.source_input_ids for output in recon.outputs][0] == [1, 2]


def test_every_verifier_verdict_is_recorded_with_its_clip_window(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    verdicts = load_replay_bundle(debug_dir).verdicts
    assert verdicts is not None
    assert verdicts.verifier_enabled is True
    # 4 reconciled anchors + 3 merged events, every one answered by the fake model.
    assert len(verdicts.verdicts) == 7
    assert all(record.status == "verdict" for record in verdicts.verdicts)
    for record in verdicts.verdicts:
        assert record.fps == 4
        assert record.clip_start_sec <= record.video_time_sec < record.clip_end_sec
    steal = next(record for record in verdicts.verdicts if record.label == CODE_STEAL)
    assert steal.verdict == "drop"
    assert steal.survived is False
    assert steal.subject_id == "cand002"
    assert (steal.clip_start_sec, steal.clip_end_sec) == (112.0, 119.0)
    goal = next(record for record in verdicts.verdicts if record.label == CODE_GOAL)
    assert goal.verdict == "keep"
    assert goal.survived is True
    assert goal.confidence == 0.8


def test_stage_flow_tracks_counts_and_ids_through_pass2(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    draft = _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    stages = load_replay_bundle(debug_dir).stages
    assert stages is not None
    by_name = {stage.name: stage for stage in stages.stages}
    assert list(by_name) == [
        "pass1_dedup",
        "anchor_reconcile",
        "verifier_events",
        "verifier_anchors",
        "period_segmentation",
        "anchor_refinement",
        "goal_stoppage_events",
        "goal_stoppage_anchors",
        "dead_time_filter",
        "pass2",
    ]
    assert (by_name["pass1_dedup"].input_count, by_name["pass1_dedup"].output_count) == (4, 3)
    assert by_name["verifier_events"].output_ids == ["cand001", "cand003"]
    assert by_name["pass2"].input_ids == ["cand001", "cand003"]
    assert list(stages.draft_event_ids.values()) == [event.id for event in draft.events]


def test_goal_links_artifact_records_one_decision_per_goal(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    draft = _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    artifact = load_replay_bundle(debug_dir).goal_links
    assert artifact is not None
    assert [record.goal_id for record in artifact.links] == ["cand001", "cand003"]
    assert {record.outcome for record in artifact.links} == {"no_candidate"}
    assert not any(event.is_lead_to_goal for event in draft.events)


def test_period_segmentation_artifact_records_periods_and_reassignments(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    artifact = load_replay_bundle(debug_dir).period_segmentation
    assert artifact is not None
    assert [period.period_number for period in artifact.periods] == [1]
    period = artifact.periods[0]
    assert period.active_sec > 0.0
    assert artifact.observed_boundaries + artifact.inferred_boundaries == 2
    assert period.start_anchor_id.startswith(("anchor", "inferred"))
    event_ids = [a.subject_id for a in artifact.assignments if a.subject_kind == "event"]
    assert event_ids == ["cand001", "cand003"]
    assert all(a.period_number == 1 for a in artifact.assignments)


def test_artifacts_contain_no_secrets_or_player_names(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    forbidden = (PLAYER_FIRST, PLAYER_LAST, GEMINI_SECRET, ROBOFLOW_SECRET, "test-key")
    texts = [path.read_text(encoding="utf-8") for path in debug_dir.rglob("*.json")]
    assert len(texts) >= len(ARTIFACT_KINDS)
    for text in texts:
        lowered = text.lower()
        assert not [term for term in forbidden if term.lower() in lowered]
        assert "files/" not in text  # no uploaded Gemini file URIs
    merged = json.loads(merged_candidates_path(debug_dir).read_text(encoding="utf-8"))
    assert "[redacted-name]" in merged["candidates"][0]["evidence"]
    assert "[redacted-secret]" in merged["candidates"][0]["evidence"]


def test_draft_is_byte_identical_with_and_without_debug_dir(
    named_request: AnalyzeJobRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without = _deterministic_draft_bytes(named_request, tmp_path, monkeypatch, None)
    with_debug = _deterministic_draft_bytes(
        named_request, tmp_path, monkeypatch, tmp_path / "debug"
    )

    assert (tmp_path / "debug" / "pipeline" / "stages.json").is_file()
    assert with_debug == without


def test_recorder_failures_never_change_or_fail_the_draft(
    named_request: AnalyzeJobRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    without = _deterministic_draft_bytes(named_request, tmp_path, monkeypatch, None)

    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("recording exploded")

    monkeypatch.setattr(ReplayRecorder, "_write", explode)
    broken = _deterministic_draft_bytes(named_request, tmp_path, monkeypatch, tmp_path / "debug")

    assert broken == without
    assert not (tmp_path / "debug" / "pipeline").exists()


# ----------------------------------------------------------------------------- units


def test_gemini_analyzer_describes_model_and_prompt_digest_without_api_calls(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    analyzer = GeminiPass1Analyzer(api_key="", model_name="gemini-test", client=object())
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=60.0, path=tmp_path / "c.mp4")

    info = analyzer.describe_request(sample_context, chunk)

    assert info.model_name == "gemini-test"
    assert info.prompt_sha256 is not None
    assert re.fullmatch(r"[0-9a-f]{64}", info.prompt_sha256)
    assert analyzer.describe_request(sample_context, chunk) == info


def test_reconcile_detailed_matches_reconcile_and_marks_trailing_start_kept(
    tmp_path: Path,
) -> None:
    chunk = VideoChunk(index=0, start_sec=0.0, end_sec=100.0, path=tmp_path / "c.mp4")
    result = Pass1ChunkResult(
        time_anchors=[
            _anchor(1.0, TimeAnchorType.PERIOD_START),
            _anchor(40.0, TimeAnchorType.STOPPAGE_START),
        ]
    )
    reconciler = AnchorReconciler()

    detailed = reconciler.reconcile_detailed([(chunk, result)], total_duration_sec=100.0)
    plain, warnings = reconciler.reconcile([(chunk, result)], total_duration_sec=100.0)

    assert [(a.type, a.video_time_sec) for a in detailed.anchors] == [
        (a.type, a.video_time_sec) for a in plain
    ]
    assert detailed.warnings == warnings
    assert [d.kind for d in detailed.decisions] == [
        AnchorDecisionKind.KEPT,
        AnchorDecisionKind.KEPT,
    ]
    assert "trailing" in detailed.decisions[1].reason


def test_redactor_replaces_names_in_free_text_only_and_secrets_everywhere() -> None:
    redactor = ArtifactRedactor(names=["Ann", "Ann Lee", "X", "\u738b"], secrets=["s3cr3t-key"])

    payload = redactor.redact(
        {
            "evidence": "Ann Lee scored; Annual review, x passes to \u738b, key=s3cr3t-key",
            "rationale": ["x ann"],
            "actingTeam": "Ann",
            "modelName": "key=s3cr3t-key",
            "c": None,
        }
    )

    assert payload["evidence"] == (
        "[redacted-name] scored; Annual review, [redacted-name] passes to [redacted-name], "
        "key=[redacted-secret]"
    )
    assert payload["rationale"] == ["[redacted-name] [redacted-name]"]
    assert payload["actingTeam"] == "Ann"
    assert payload["modelName"] == "key=[redacted-secret]"
    assert payload["c"] is None


def test_stoppage_end_inferred_by_the_verifier_gets_a_stable_replay_id(tmp_path: Path) -> None:
    recorder = ReplayRecorder(tmp_path, UUID(int=1))
    inferred_end = Pass1AnchorCandidate(
        video_time_sec=25.0,
        period_number=1,
        type=TimeAnchorType.STOPPAGE_END,
        confidence=0.5,
        needs_review=True,
    )

    recorder.record_verification(
        [], [], VerificationResult(events=[], anchors=[inferred_end]), True, None
    )
    recorder.record_anchor_refinement([inferred_end], [inferred_end])

    stages = load_replay_bundle(tmp_path).stages
    assert stages is not None
    by_name = {stage.name: stage for stage in stages.stages}
    assert by_name["verifier_anchors"].output_ids == ["inferred001"]
    assert by_name["anchor_refinement"].input_ids == ["inferred001"]


def test_disabled_recorder_writes_nothing(tmp_path: Path) -> None:
    recorder = ReplayRecorder(None, UUID(int=1))

    recorder.record_dead_time([], [])

    assert recorder.enabled is False
    assert list(tmp_path.iterdir()) == []


def test_loader_rejects_missing_dirs_and_unsupported_versions(tmp_path: Path) -> None:
    with pytest.raises(ReplayBundleError, match="not found"):
        load_replay_bundle(tmp_path / "missing")

    stage_file = stages_path(tmp_path)
    stage_file.parent.mkdir(parents=True)
    stage_file.write_text(
        json.dumps({"artifactSchemaVersion": 99, "jobId": str(UUID(int=1))}), encoding="utf-8"
    )
    with pytest.raises(ReplayBundleError, match="unsupported artifactSchemaVersion"):
        load_replay_bundle(tmp_path)


def test_loader_returns_an_empty_bundle_for_a_debug_dir_without_artifacts(
    tmp_path: Path,
) -> None:
    bundle = load_replay_bundle(tmp_path)

    assert bundle.chunks == []
    assert bundle.merged_candidates is None
    assert bundle.verdicts is None
    assert bundle.anchor_reconciliation is None
    assert bundle.stages is None


# ----------------------------------------------------------------------------- review follow-ups


class _LeftWingPass1(_ScriptedPass1):
    """Scripted Pass 1 whose event evidence mentions the lineup surname "Left"."""

    def analyze_chunk(self, context: AnalysisContext, chunk: VideoChunk) -> Pass1ChunkResult:
        result = super().analyze_chunk(context, chunk)
        for event in result.period_events:
            event.evidence = "Left scores from the left wing"
        return result


def test_names_matching_enum_values_keep_typed_fields_and_the_bundle_loads(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    snapshot = named_request.match_snapshot
    lineup = list(snapshot.lineup)
    lineup[0] = lineup[0].model_copy(update={"first_name": "Unknown", "last_name": "Left"})
    request = named_request.model_copy(
        update={"match_snapshot": snapshot.model_copy(update={"lineup": lineup})}
    )
    orchestrator = _orchestrator(tmp_path)
    orchestrator._pass1 = _LeftWingPass1()  # noqa: SLF001 - swap the scripted analyzer
    debug_dir = tmp_path / "debug"

    orchestrator.run(request, debug_dir=debug_dir)

    bundle = load_replay_bundle(debug_dir)
    assert bundle.chunks[0].response.tracked_attack_direction == "left"
    assert bundle.chunks[1].response.period_events[0].acting_team == "unknown"
    assert bundle.merged_candidates is not None
    goal = next(c for c in bundle.merged_candidates.candidates if c.prompt_code == CODE_GOAL)
    assert goal.tracked_attack_direction == "left"
    assert goal.evidence == "[redacted-name] scores from the [redacted-name] wing"


def test_loader_wraps_invalid_utf8_in_replay_bundle_error(tmp_path: Path) -> None:
    stage_file = stages_path(tmp_path)
    stage_file.parent.mkdir(parents=True)
    stage_file.write_bytes(b'{"artifactSchemaVersion": 1, "x": "\xff\xfe"}')

    with pytest.raises(ReplayBundleError, match="Cannot read debug artifact"):
        load_replay_bundle(tmp_path)


def test_reused_debug_dir_holds_only_the_latest_job(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"
    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)
    second = named_request.model_copy(update={"job_id": UUID(int=42)})

    _orchestrator_with(tmp_path).run(second, debug_dir=debug_dir)

    bundle = load_replay_bundle(debug_dir)
    assert [chunk.chunk_index for chunk in bundle.chunks] == [0]
    assert bundle.chunks[0].job_id == second.job_id
    assert bundle.stages is not None
    assert bundle.stages.job_id == second.job_id


def test_loader_rejects_artifacts_from_different_jobs(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"
    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)
    stale = json.loads(chunk_raw_path(debug_dir, 1).read_text(encoding="utf-8"))
    stale["jobId"] = str(UUID(int=7))
    chunk_raw_path(debug_dir, 1).write_text(json.dumps(stale), encoding="utf-8")

    with pytest.raises(ReplayBundleError, match="mixes artifacts of jobs"):
        load_replay_bundle(debug_dir)


def test_chained_stoppage_merges_attribute_every_absorbed_input_exactly(tmp_path: Path) -> None:
    bounds = ((0.0, 60.0), (20.0, 80.0), (25.0, 85.0))
    pairs = ((30.0, 40.0, 0.6), (32.0, 42.0, 0.7), (34.0, 44.0, 0.8))
    chunk_results = []
    for index, ((start, end), (stop_start, stop_end, conf)) in enumerate(
        zip(bounds, pairs, strict=True)
    ):
        chunk = VideoChunk(index=index, start_sec=start, end_sec=end, path=tmp_path / "c.mp4")
        result = Pass1ChunkResult(
            time_anchors=[
                _anchor(stop_start - start, TimeAnchorType.STOPPAGE_START, conf),
                _anchor(stop_end - start, TimeAnchorType.STOPPAGE_END, conf),
            ]
        )
        chunk_results.append((chunk, result))

    detailed = AnchorReconciler(merge_window_sec=3.0).reconcile_detailed(
        chunk_results, total_duration_sec=100.0
    )

    assert [a.video_time_sec for a in detailed.anchors] == [34.0, 44.0]
    by_time = {item.video_time_sec: item.input_id for item in detailed.inputs}
    decisions = {d.input_id: d for d in detailed.decisions}
    for time_sec, output_index in ((30.0, 0), (32.0, 0), (40.0, 1), (42.0, 1)):
        decision = decisions[by_time[time_sec]]
        assert decision.kind == AnchorDecisionKind.COLLAPSED
        assert decision.output_index == output_index
    assert decisions[by_time[34.0]].kind == AnchorDecisionKind.PAIRED
    assert decisions[by_time[44.0]].kind == AnchorDecisionKind.PAIRED


def _reconcile_chunks(
    tmp_path: Path,
    chunks: list[tuple[tuple[float, float], list[tuple[float, TimeAnchorType, float]]]],
):
    """Reconcile absolute-time stoppage anchors given per chunk as (bounds, anchors)."""
    chunk_results = []
    for index, ((start, end), anchors) in enumerate(chunks):
        chunk = VideoChunk(index=index, start_sec=start, end_sec=end, path=tmp_path / "c.mp4")
        raw = [_anchor(time_sec - start, kind, conf) for time_sec, kind, conf in anchors]
        chunk_results.append((chunk, Pass1ChunkResult(time_anchors=raw)))
    return AnchorReconciler(merge_window_sec=3.0).reconcile_detailed(
        chunk_results, total_duration_sec=100.0
    )


def _decision_at(detailed, time_sec: float, kind: TimeAnchorType):
    input_id = next(
        item.input_id
        for item in detailed.inputs
        if item.video_time_sec == time_sec and item.type == kind
    )
    return next(d for d in detailed.decisions if d.input_id == input_id)


def test_absorbed_stoppage_whose_survivor_was_discarded_is_not_reattached(
    tmp_path: Path,
) -> None:
    start, end = TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END
    detailed = _reconcile_chunks(
        tmp_path,
        [
            ((0.0, 60.0), [(10.0, start, 0.6), (20.0, end, 0.6)]),
            ((5.0, 65.0), [(11.0, start, 0.7), (21.0, end, 0.7)]),
            ((8.0, 68.0), [(15.0, start, 0.8), (22.0, end, 0.8)]),
        ],
    )

    # [10,20] is absorbed into [11,21], which overlap selection then replaces with [15,22].
    assert [a.video_time_sec for a in detailed.anchors] == [15.0, 22.0]
    for time_sec, kind in ((10.0, start), (20.0, end)):
        decision = _decision_at(detailed, time_sec, kind)
        assert decision.kind == AnchorDecisionKind.ORPHANED
        assert decision.output_index is None
        assert "later discarded" in decision.reason


def test_filtered_unpaired_endpoint_is_attributed_to_its_matched_interval(
    tmp_path: Path,
) -> None:
    start, end = TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END
    detailed = _reconcile_chunks(
        tmp_path,
        [
            ((0.0, 60.0), [(10.0, start, 0.9), (19.0, end, 0.9), (20.0, end, 0.9)]),
            ((5.0, 65.0), [(19.5, start, 0.9), (22.0, end, 0.9)]),
        ],
    )

    outputs = [(a.type, a.video_time_sec) for a in detailed.anchors]
    assert outputs == [(start, 10.0), (end, 19.0), (start, 19.5), (end, 22.0)]
    decision = _decision_at(detailed, 20.0, end)
    assert decision.kind == AnchorDecisionKind.COLLAPSED
    # End 19 is closer, but the unpaired end 20 was matched to the interval ending at 22.
    assert decision.output_index == outputs.index((end, 22.0))


# ----------------------------------------------------------------------------- #182


class _ContextRecordingPass1(_ScriptedPass1):
    """Scripted Pass 1 that records the chunk context the orchestrator hands each chunk."""

    def __init__(self) -> None:
        self.contexts: dict[int, Pass1ChunkContext | None] = {}

    def analyze_chunk_in_context(self, context, chunk, chunk_context):
        self.contexts[chunk.index] = chunk_context
        return self.analyze_chunk(context, chunk)

    def describe_request(self, context, chunk, chunk_context=None):
        period = chunk_context.period if chunk_context and chunk_context.period else None
        return Pass1RequestInfo(model_name="m", prompt_sha256=f"period={period}")


@pytest.mark.parametrize(("concurrency", "expected"), [(1, ChunkPeriodHint(1, 130.0)), (2, None)])
def test_each_chunk_gets_the_period_its_earlier_chunks_reveal(
    named_request: AnalyzeJobRequest,
    tmp_path: Path,
    concurrency: int,
    expected: ChunkPeriodHint | None,
) -> None:
    pass1 = _ContextRecordingPass1()
    orchestrator = _orchestrator_with(
        tmp_path, ffmpeg=_TwoChunkFFmpeg(), pass1=pass1, pass1_max_concurrency=concurrency
    )
    debug_dir = tmp_path / "debug"

    orchestrator.run(named_request, debug_dir=debug_dir)

    assert pass1.contexts[0] == Pass1ChunkContext(period=None)
    assert pass1.contexts[1] == Pass1ChunkContext(period=expected)
    # The recorded prompt digest is the one of the request actually sent.
    recorded = load_replay_bundle(debug_dir).chunks[1].prompt_sha256
    assert recorded == f"period={expected}"


def test_goal_causes_artifact_records_every_backtracking_clip(
    named_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"

    _orchestrator(tmp_path).run(named_request, debug_dir=debug_dir)

    payload = json.loads((debug_dir / "verifier/goal_causes.json").read_text(encoding="utf-8"))
    assert payload["artifactType"] == "verifier_goal_causes"
    causes = payload["goalCauses"]
    assert causes
    assert all(item["goalId"].startswith("cand") for item in causes)
    # The fake model answers with verifier verdicts, i.e. without any cause.
    assert {item["status"] for item in causes} == {"no_cause"}


def test_created_goal_causes_get_stable_ids_in_the_verifier_stage(tmp_path: Path) -> None:
    from tests.support import make_candidate, make_context
    from video_analyzer.verifier.models import GoalCauseOutcome, GoalCauseStatus

    context = make_context()
    goal = make_candidate(context, "Goal", is_positive=False, time_sec=100.0)
    cause = make_candidate(context, "Player Beaten", is_positive=False, time_sec=96.0)
    recorder = ReplayRecorder(tmp_path, UUID(int=1))
    outcome = GoalCauseOutcome(
        item_id=1,
        goal_video_time_sec=100.0,
        goal_event_definition_id=goal.definition.event_definition_id,
        clip_start_sec=90.0,
        clip_end_sec=101.0,
        status=GoalCauseStatus.CREATED,
        cause_video_time_sec=96.0,
        detail="beaten",
        goal_object_id=id(goal),
        cause_object_id=id(cause),
    )
    verification = VerificationResult(
        events=[cause, goal], anchors=[], goal_causes=[outcome], goal_cause_candidates=[cause]
    )

    recorder.record_verification([goal], [], verification, True, "m")

    payload = json.loads((tmp_path / "verifier/goal_causes.json").read_text(encoding="utf-8"))
    record = payload["goalCauses"][0]
    assert record["causeId"] == "goal_cause001"
    assert record["goalId"] == "untracked"
    assert record["rationale"] == "beaten"
    stages = json.loads((tmp_path / "pipeline/stages.json").read_text(encoding="utf-8"))
    assert stages["stages"][0]["outputIds"][0] == "goal_cause001"
