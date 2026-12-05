"""Pass 2 replay (#206): input reconstruction, --skip-ocr, run identity and path safety."""

from __future__ import annotations

import copy
import json
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from tests.support import make_context
from tests.test_orchestrator_and_api import MockDetector, MockFFmpegClient
from tests.test_replay_artifacts import (
    FIXED_START_UTC,
    PLAYER_FIRST,
    PLAYER_LAST,
    _orchestrator,
)
from video_analyzer.config import Settings
from video_analyzer.debug.models import (
    GoalCauseArtifactRecord,
    GoalCausesArtifact,
    MergedCandidateRecord,
    MergedCandidatesArtifact,
    StagesArtifact,
)
from video_analyzer.debug.replay_bundle import ReplayBundle, load_replay_bundle
from video_analyzer.eval.pass2_replay import (
    Pass2ReplayError,
    Pass2ReplayPlan,
    assemble_replay_draft,
    check_replay_paths,
    execute_pass2_replay,
    rebuild_pass2_inputs,
)
from video_analyzer.eval.pass2_run import read_manifest
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapResolutionResult
from video_analyzer.pipeline import orchestrator as orchestrator_module
from video_analyzer.pipeline.factory import ForbiddenCapResolver, assemble_replay_orchestrator
from video_analyzer.pipeline.orchestrator import Pass2ReplayJob, VideoAnalysisOrchestrator
from video_analyzer.schemas.request import AnalyzeJobRequest, RuntimeHints
from video_analyzer.sport.context import build_analysis_context
from video_analyzer.verifier.models import GOAL_CAUSE_BACKTRACKED_REASON


@pytest.fixture
def live_request(sample_job_request: AnalyzeJobRequest) -> AnalyzeJobRequest:
    """Sample request with a named first lineup entry and a fixed video start."""
    snapshot = sample_job_request.match_snapshot
    lineup = list(snapshot.lineup)
    lineup[0] = lineup[0].model_copy(update={"first_name": PLAYER_FIRST, "last_name": PLAYER_LAST})
    return sample_job_request.model_copy(
        update={
            "video_start_utc": FIXED_START_UTC,
            "match_snapshot": snapshot.model_copy(update={"lineup": lineup}),
        }
    )


# ----------------------------------------------------------------------------- helpers


class _CountingCapResolver(BaseCapResolver):
    """Reads cap 7 for every crop bundle and counts the calls."""

    def __init__(self) -> None:
        self.calls = 0

    def resolve(self, selected_crops, allowed_cap_numbers, *args, **kwargs) -> CapResolutionResult:
        self.calls += 1
        return CapResolutionResult(
            resolved_cap_number=7, confidence=0.92, candidate_scores={7: 0.92}, reasoning="seven"
        )


def _live_run(
    request: AnalyzeJobRequest, tmp_path: Path
) -> tuple[dict[str, Any], Path, dict[str, Any]]:
    """Run the scripted live pipeline; returns the draft, its debug dir and Pass 2's inputs."""
    debug_dir = tmp_path / "v4_debug"
    orchestrator = _orchestrator(tmp_path)
    captured: dict[str, Any] = {}
    original = orchestrator._run_pass2  # noqa: SLF001

    def spy(**kwargs: Any) -> Any:
        captured.update(kwargs)
        return original(**kwargs)

    orchestrator._run_pass2 = spy  # type: ignore[method-assign]  # noqa: SLF001
    draft = orchestrator.run(request, debug_dir=debug_dir)
    return draft.model_dump(mode="json", by_alias=True), debug_dir, captured


def _candidate_state(candidate: Pass1EventCandidate) -> dict[str, Any]:
    state = {f.name: getattr(candidate, f.name) for f in fields(candidate)}
    state["confidence"] = round(candidate.confidence, 4)
    state.pop("evidence")  # redacted in the saved artifacts and never read by Pass 2
    return state


def _replay_orchestrator(
    tmp_path: Path, resolver: BaseCapResolver | None
) -> tuple[VideoAnalysisOrchestrator, Any]:
    settings = Settings(
        _env_file=None,
        internal_api_key="test-key",
        work_dir=str(tmp_path),
        pass2_phase_b_max_concurrency=1,
    )
    resolvers = None if resolver is None else (resolver, None)
    return assemble_replay_orchestrator(settings, MockFFmpegClient(), MockDetector(), resolvers)  # type: ignore[arg-type]


# ----------------------------------------------------------------------------- round trip


def test_rebuilt_candidates_equal_the_candidates_the_live_pipeline_gave_pass2(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, live = _live_run(live_request, tmp_path)
    analysis = build_analysis_context(live_request.match_snapshot, live_request.runtime_hints)

    rebuilt = rebuild_pass2_inputs(draft, load_replay_bundle(debug_dir), analysis)

    assert len(live["candidates"]) >= 2
    assert [_candidate_state(c) for c in rebuilt.candidates] == [
        _candidate_state(c) for c in live["candidates"]
    ]
    assert rebuilt.lead_to_goal_causes == live["lead_to_goal_causes"]
    assert rebuilt.stoppage_intervals == dict(live["stoppage_intervals"])
    assert rebuilt.source_job_id == live_request.job_id


def test_rebuild_refuses_a_draft_of_another_run(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    draft["jobId"] = str(uuid4())
    analysis = make_context()

    with pytest.raises(Pass2ReplayError, match="holds job"):
        rebuild_pass2_inputs(draft, load_replay_bundle(debug_dir), analysis)


def test_rebuild_refuses_a_bundle_without_stage_ids(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    bundle = load_replay_bundle(debug_dir)
    bundle.stages = None

    with pytest.raises(Pass2ReplayError, match="stages.json"):
        rebuild_pass2_inputs(draft, bundle, make_context())


def test_rebuild_names_a_draft_event_without_a_candidate_id(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    draft["events"][0]["id"] = str(uuid4())

    with pytest.raises(Pass2ReplayError, match=draft["events"][0]["id"]):
        rebuild_pass2_inputs(draft, load_replay_bundle(debug_dir), make_context())


def test_goal_cause_created_by_backtracking_is_rebuilt_from_its_goal() -> None:
    context = make_context()
    goal = next(d for d in context.event_catalog if d.name == "Goal" and d.is_positive)
    steal = next(d for d in context.event_catalog if d.name == "Steal")
    job_id = uuid4()
    goal_event, cause_event = uuid4(), uuid4()
    draft = {
        "jobId": str(job_id),
        "events": [
            _draft_item(cause_event, steal, 40.0, [GOAL_CAUSE_BACKTRACKED_REASON]),
            _draft_item(goal_event, goal, 45.0, []),
        ],
        "timeAnchors": [],
        "diagnostics": {"orientation": {"defendedSideByPeriod": {"1": "right"}}},
    }
    bundle = ReplayBundle(
        debug_dir=Path("."),
        merged_candidates=MergedCandidatesArtifact(
            job_id=job_id,
            raw_event_count=1,
            candidates=[
                MergedCandidateRecord(
                    candidate_id="cand001",
                    video_time_sec=45.0,
                    period_number=1,
                    event_definition_id=goal.event_definition_id,
                    prompt_code=goal.prompt_code,
                    acting_team="tracked",
                    tracked_attack_direction="left",
                    goal_side="left",
                    cap_color_hint="white",
                    confidence=0.9,
                    needs_review=False,
                )
            ],
        ),
        stages=StagesArtifact(
            job_id=job_id,
            draft_event_ids={"goal_cause001": cause_event, "cand001": goal_event},
        ),
        goal_causes=GoalCausesArtifact(
            job_id=job_id,
            goal_causes=[
                GoalCauseArtifactRecord(
                    item_id=1,
                    goal_id="cand001",
                    goal_video_time_sec=45.0,
                    goal_event_definition_id=goal.event_definition_id,
                    clip_start_sec=30.0,
                    clip_end_sec=46.0,
                    status="created",
                    cause_id="goal_cause001",
                )
            ],
        ),
    )

    inputs = rebuild_pass2_inputs(draft, bundle, context)

    cause = inputs.candidates[0]
    assert cause.acting_team == "tracked"
    assert cause.tracked_attack_direction == "left"
    assert cause.review_reasons == [GOAL_CAUSE_BACKTRACKED_REASON]
    assert cause.orientation_defended_side == "right"
    assert cause.event_id == cause_event


def test_goal_cause_without_a_goal_record_is_refused_instead_of_defaulted() -> None:
    context = make_context()
    steal = next(d for d in context.event_catalog if d.name == "Steal")
    job_id, cause_event = uuid4(), uuid4()
    draft = {
        "jobId": str(job_id),
        "events": [_draft_item(cause_event, steal, 40.0, [GOAL_CAUSE_BACKTRACKED_REASON])],
        "timeAnchors": [],
        "diagnostics": {},
    }
    bundle = ReplayBundle(
        debug_dir=Path("."),
        merged_candidates=MergedCandidatesArtifact(job_id=job_id, raw_event_count=0, candidates=[]),
        stages=StagesArtifact(job_id=job_id, draft_event_ids={"goal_cause001": cause_event}),
        goal_causes=None,
    )

    with pytest.raises(Pass2ReplayError, match="goal_cause001"):
        rebuild_pass2_inputs(draft, bundle, context)


def _draft_item(event_id: UUID, definition: Any, time_sec: float, reasons: list[str]) -> dict:
    return {
        "id": str(event_id),
        "eventDefinitionId": str(definition.event_definition_id),
        "promptCode": definition.prompt_code,
        "eventName": definition.name,
        "periodNumber": 1,
        "videoTimeSec": time_sec,
        "eventConfidence": 0.9,
        "reviewReasons": reasons,
    }


# ----------------------------------------------------------------------------- skip-ocr


def _replay_plan(
    request: AnalyzeJobRequest, draft: dict[str, Any], debug_dir: Path, tmp_path: Path, skip: bool
) -> Pass2ReplayPlan:
    return Pass2ReplayPlan(
        draft=draft,
        bundle=load_replay_bundle(debug_dir),
        video_path=tmp_path / "match.mp4",
        snapshot=request.match_snapshot,
        hints=RuntimeHints(),
        debug_dir=tmp_path / "rerun_debug",
        skip_ocr=skip,
    )


def test_skip_ocr_replay_makes_zero_cap_resolver_calls(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    resolver = _CountingCapResolver()
    # A counting resolver is wired, so only the skip flag can keep it from being called.
    orchestrator, detector = _replay_orchestrator(tmp_path, resolver)
    plan = _replay_plan(live_request, draft, debug_dir, tmp_path, skip=True)

    result = execute_pass2_replay(plan, orchestrator, detector, uuid4())

    assert resolver.calls == 0
    assert detector.call_count > 0
    assert result.manifest.detector_calls == detector.call_count
    assert result.gemini_usage.total.call_count == 0
    assert all(e["matchLineupId"] is None for e in result.draft["events"])


def test_skip_ocr_replay_works_with_the_forbidden_resolver_stub(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    orchestrator, detector = _replay_orchestrator(tmp_path, None)
    assert isinstance(orchestrator._cap_resolver, ForbiddenCapResolver)  # noqa: SLF001
    plan = _replay_plan(live_request, draft, debug_dir, tmp_path, skip=True)

    result = execute_pass2_replay(plan, orchestrator, detector, uuid4())

    warnings = result.draft["diagnostics"]["warnings"]
    assert not any("cap resolution failed" in warning for warning in warnings)
    assert len(result.draft["events"]) == len(draft["events"])


def test_replay_without_skip_ocr_does_call_the_resolver(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    resolver = _CountingCapResolver()
    orchestrator, detector = _replay_orchestrator(tmp_path, resolver)
    plan = _replay_plan(live_request, draft, debug_dir, tmp_path, skip=False)

    result = execute_pass2_replay(plan, orchestrator, detector, uuid4())

    assert resolver.calls > 0
    assert result.manifest.skip_ocr is False
    assert result.draft["diagnostics"]["geminiUsage"] is not None


def test_replay_binds_the_run_to_a_new_job_id_and_leaves_inputs_untouched(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    draft, debug_dir, _ = _live_run(live_request, tmp_path)
    draft_before = copy.deepcopy(draft)
    files_before = {p: p.read_bytes() for p in debug_dir.rglob("*") if p.is_file()}
    orchestrator, detector = _replay_orchestrator(tmp_path, None)
    plan = _replay_plan(live_request, draft, debug_dir, tmp_path, skip=True)
    new_job = uuid4()

    result = execute_pass2_replay(plan, orchestrator, detector, new_job)

    assert draft == draft_before
    assert {p: p.read_bytes() for p in debug_dir.rglob("*") if p.is_file()} == files_before
    assert result.draft["jobId"] == str(new_job) != draft["jobId"]
    assert result.draft["timeAnchors"] == draft["timeAnchors"]
    manifest = read_manifest(plan.debug_dir)
    assert manifest is not None
    assert (manifest.job_id, manifest.source_job_id) == (new_job, live_request.job_id)
    assert manifest.skip_ocr is True
    assert list(plan.debug_dir.glob("event_*_pass2.json"))


def test_replay_scales_the_gemini_budget_to_the_probed_video_duration(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    orchestrator, _ = _replay_orchestrator(tmp_path, None)
    scaled: list[float] = []
    original = orchestrator._apply_duration_scaled_limits  # noqa: SLF001

    def spy(scope: Any, probe: Any) -> Any:
        scaled.append(probe.duration_sec)
        return original(scope, probe)

    monkeypatch.setattr(orchestrator, "_apply_duration_scaled_limits", spy)
    job = Pass2ReplayJob(
        video_path=tmp_path / "match.mp4",
        request=live_request,
        candidates=[],
        video_start_utc=live_request.video_start_utc,  # type: ignore[arg-type]
        debug_dir=tmp_path / "debug",
        skip_ocr=False,
    )

    orchestrator.replay_pass2(job)

    assert len(scaled) == 1


def test_skip_ocr_leaves_goalkeeper_events_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    orchestrator, _ = _replay_orchestrator(tmp_path, None)
    lineup_id = uuid4()
    attribution = SimpleNamespace(
        match_lineup_id=lineup_id,
        resolved_cap_number=13,
        candidate_lineup_ids=[],
        needs_review=False,
        review_reasons=[],
        to_debug_dict=dict,
    )
    monkeypatch.setattr(orchestrator_module, "attribute_goalkeeper", lambda *_: attribution)
    built: list[Any] = []
    monkeypatch.setattr(
        orchestrator,
        "_build_draft_event",
        lambda _candidate, lineup, *_: built.append(lineup),
    )
    item = SimpleNamespace(candidate=None, event_index=1)
    counters = SimpleNamespace(record_event=lambda *_: None)

    for skip, expected in ((True, (None, None)), (False, (lineup_id, 13))):
        ctx = SimpleNamespace(skip_ocr=skip, debug_dir=None, lead_to_goal_indices=frozenset())
        orchestrator._finish_goalkeeper_event(item, None, ctx, None, counters)  # noqa: SLF001
        actual = (built[-1].match_lineup_id, built[-1].resolved_cap_number)
        assert actual == expected


def test_replay_pass2_runs_only_the_pass2_stage(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    orchestrator, _ = _replay_orchestrator(tmp_path, None)
    job = Pass2ReplayJob(
        video_path=tmp_path / "match.mp4",
        request=live_request,
        candidates=[],
        video_start_utc=live_request.video_start_utc,  # type: ignore[arg-type]
        debug_dir=tmp_path / "debug",
        skip_ocr=True,
    )

    outcome = orchestrator.replay_pass2(job)

    assert outcome.events == []
    with pytest.raises(RuntimeError, match="never call Pass 1"):
        orchestrator._pass1.analyze_chunk(None, None)  # type: ignore[arg-type]  # noqa: SLF001


# ----------------------------------------------------------------------------- draft + paths


def test_assemble_replay_draft_swaps_events_and_keeps_anchors_verbatim() -> None:
    draft = {
        "jobId": str(uuid4()),
        "events": [{"id": "old"}],
        "timeAnchors": [{"id": "a"}],
        "diagnostics": {"warnings": ["w"], "timingsSec": {"total": 5.0}},
    }
    original = copy.deepcopy(draft)
    new_job = uuid4()
    events = [{"matchLineupId": str(uuid4())}, {"matchLineupId": None}]

    replayed = assemble_replay_draft(
        draft,
        events,
        job_id=new_job,
        notes=["note"],
        timings={"pass2Tracking": 1.0},
        gemini_usage={"total": {}},
        windows_processed=2,
    )

    assert draft == original
    assert replayed["jobId"] == str(new_job)
    assert replayed["events"] == events
    assert replayed["timeAnchors"] == draft["timeAnchors"]
    diagnostics = replayed["diagnostics"]
    assert (diagnostics["resolvedActorCount"], diagnostics["unresolvedActorCount"]) == (1, 1)
    assert diagnostics["warnings"] == ["w", "note"]
    assert diagnostics["timingsSec"] == {"total": 5.0, "pass2Tracking": 1.0}
    assert diagnostics["pass2WindowsProcessed"] == 2


def test_assemble_replay_draft_drops_the_source_runs_stale_player_presences() -> None:
    draft = {"events": [], "playerPresences": [{"matchLineupId": "x"}], "diagnostics": {}}

    replayed = assemble_replay_draft(
        draft, [], job_id=uuid4(), notes=[], timings={}, gemini_usage={}, windows_processed=0
    )

    assert replayed["playerPresences"] == []
    assert draft["playerPresences"] == [{"matchLineupId": "x"}]


def _paths(tmp_path: Path) -> dict[str, Path]:
    source = tmp_path / "v4"
    (source / "pass1").mkdir(parents=True)
    (source / "pass1" / "merged_candidates.json").write_text("{}", encoding="utf-8")
    return {
        "inputs": [tmp_path / "draft.json"],  # type: ignore[dict-item]
        "replay_debug_dir": source,
        "debug_dir": tmp_path / "rerun",
        "draft_out": tmp_path / "out" / "draft.json",
    }


def test_check_replay_paths_accepts_distinct_new_locations(tmp_path: Path) -> None:
    assert check_replay_paths(**_paths(tmp_path)) is None


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (lambda p: {"debug_dir": p["replay_debug_dir"]}, "separate"),
        (lambda p: {"debug_dir": p["replay_debug_dir"] / "rerun"}, "separate"),
        (lambda p: {"debug_dir": p["replay_debug_dir"].parent}, "separate"),
        (lambda p: {"draft_out": p["inputs"][0]}, "overwrite an input"),
        (
            lambda p: {"draft_out": p["replay_debug_dir"] / "pass1" / "merged_candidates.json"},
            "overwrite an input",
        ),
        (lambda p: {"draft_out": p["debug_dir"] / "draft.json"}, "overwrite an input"),
    ],
)
def test_check_replay_paths_refuses_unsafe_outputs(
    tmp_path: Path, override: Any, message: str
) -> None:
    paths = _paths(tmp_path)
    paths.update(override(paths))

    assert message in (check_replay_paths(**paths) or "")


def test_check_replay_paths_refuses_a_draft_out_that_hard_links_an_input(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["inputs"][0].write_text("{}", encoding="utf-8")
    link = tmp_path / "out" / "link.json"
    link.parent.mkdir()
    try:
        link.hardlink_to(paths["inputs"][0])
    except OSError:
        pytest.skip("hard links are not supported here")
    paths["draft_out"] = link

    assert "hard link" in (check_replay_paths(**paths) or "")


def test_check_replay_paths_refuses_a_draft_out_that_is_an_existing_directory(
    tmp_path: Path,
) -> None:
    paths = _paths(tmp_path)
    paths["draft_out"] = tmp_path / "elsewhere"
    paths["draft_out"].mkdir()

    assert "not a directory" in (check_replay_paths(**paths) or "")


@pytest.mark.parametrize("relative", ["", ".."])
def test_check_replay_paths_refuses_a_draft_out_that_is_or_contains_the_debug_dir(
    tmp_path: Path, relative: str
) -> None:
    paths = _paths(tmp_path)
    paths["draft_out"] = (paths["debug_dir"] / relative).resolve()

    assert "--debug-dir" in (check_replay_paths(**paths) or "")


def test_check_replay_paths_refuses_a_non_empty_debug_dir(tmp_path: Path) -> None:
    paths = _paths(tmp_path)
    paths["debug_dir"].mkdir()
    (paths["debug_dir"] / "event_001_pass2.json").write_text("{}", encoding="utf-8")

    assert "new or empty" in (check_replay_paths(**paths) or "")


def test_replay_runs_from_json_roundtrip_of_the_draft(
    live_request: AnalyzeJobRequest,
    tmp_path: Path,
) -> None:
    """The CLI reads the draft from disk: every rebuilt field must survive JSON."""
    draft, debug_dir, live = _live_run(live_request, tmp_path)
    on_disk = json.loads(json.dumps(draft))
    analysis = build_analysis_context(live_request.match_snapshot, live_request.runtime_hints)

    rebuilt = rebuild_pass2_inputs(on_disk, load_replay_bundle(debug_dir), analysis)

    assert [c.event_id for c in rebuilt.candidates] == [c.event_id for c in live["candidates"]]


def test_bundle_loader_refuses_a_path_that_leaves_the_debug_dir(tmp_path: Path) -> None:
    from video_analyzer.debug.models import StagesArtifact
    from video_analyzer.debug.replay_bundle import ReplayBundleError, _load

    root = tmp_path / "debug"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")

    with pytest.raises(ReplayBundleError, match="is outside"):
        _load(root / ".." / "outside.json", StagesArtifact, root)
