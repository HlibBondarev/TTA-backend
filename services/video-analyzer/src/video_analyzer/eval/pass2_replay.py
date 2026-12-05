"""Rebuild the Pass 2 inputs of a finished run from its saved artifacts and re-run Pass 2 (#206).

``replay-pass2`` skips Pass 1 and the verifier (no Gemini video calls): the candidates the live
pipeline handed to Pass 2 are reconstructed from the draft, ``pass1/merged_candidates.json``,
``verifier/verdicts.json``, ``verifier/goal_causes.json`` and ``pipeline/stages.json``. The time
anchors and the verified stoppage intervals are copied verbatim from the draft.

The reconstruction is exact for every field Pass 2 reads, with these documented limits: the
confidence is the draft's (rounded to 4 decimals), the pre-Pass 2 review reasons are the
draft's reasons minus those Pass 2 itself adds, and the free-text ``evidence`` is not restored
(the saved artifacts hold it redacted, and Pass 2 never reads it).
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

# Importing the orchestrator first breaks the existing debug <-> pipeline import cycle.
from video_analyzer.pipeline.orchestrator import (  # isort: skip
    Pass2ReplayJob,
    VideoAnalysisOrchestrator,
)
from video_analyzer.debug.models import (
    GoalCauseArtifactRecord,
    MergedCandidateRecord,
    VerdictArtifactRecord,
)
from video_analyzer.debug.recorder import UNTRACKED_ID
from video_analyzer.debug.replay_bundle import ReplayBundle, replay_bundle_paths
from video_analyzer.detectors.counting import CountingDetector
from video_analyzer.eval.goal_link_replay import verified_stoppage_starts
from video_analyzer.eval.goalkeeper_replay import PASS2_ACTOR_REASONS
from video_analyzer.eval.pass2_run import Pass2RunManifest, write_manifest
from video_analyzer.eval.period_replay import draft_anchor_candidates, validate_draft
from video_analyzer.pass1.dead_time_filter import build_stoppage_intervals
from video_analyzer.pass1.goal_linker import Interval
from video_analyzer.pass1.models import (
    ACTING_TEAM_TRACKED,
    ACTING_TEAM_UNKNOWN,
    Pass1EventCandidate,
)
from video_analyzer.pass2.goalkeeper_attribution import GOALKEEPER_ATTRIBUTION_REASONS
from video_analyzer.schemas.draft import GeminiUsageDiagnostics, TimeAnchorType
from video_analyzer.schemas.request import (
    AnalysisOptions,
    AnalyzeJobRequest,
    MatchSnapshot,
    RuntimeHints,
    VideoSource,
)
from video_analyzer.sport.context import AnalysisContext, build_analysis_context
from video_analyzer.sport.events import EventDefinition
from video_analyzer.verifier.models import VerdictKind, VerdictStatus

_KEY_JOB_ID = "jobId"
_KEY_EVENTS = "events"
_KEY_ID = "id"
_GOAL_CAUSE_ID_PREFIX = "goal_cause"
_RETIME_NO_EFFECT = VerdictKind.RETIME
_TIME_DECIMALS = 3
_PASS2_REASONS = PASS2_ACTOR_REASONS | GOALKEEPER_ATTRIBUTION_REASONS


class Pass2ReplayError(ValueError):
    """Raised when the saved artifacts cannot reproduce the Pass 2 inputs."""


@dataclass(frozen=True, slots=True)
class Pass2ReplayInputs:
    """Everything ``_run_pass2`` needs besides the video and the request."""

    candidates: list[Pass1EventCandidate]
    lead_to_goal_causes: frozenset[int]
    """0-based candidate indices, as the live goal linker reports them."""
    stoppage_intervals: dict[int, list[Interval]]
    source_job_id: UUID


@dataclass(frozen=True, slots=True)
class _RebuildContext:
    """Read-only lookups shared by every rebuilt candidate."""

    analysis: AnalysisContext
    catalog: Mapping[UUID, EventDefinition]
    candidate_by_event_id: Mapping[str, str]
    merged: Mapping[str, MergedCandidateRecord]
    verdicts: Mapping[str, VerdictArtifactRecord]
    goal_causes: Mapping[str, GoalCauseArtifactRecord]
    defended_side_by_period: Mapping[str, str]


def rebuild_pass2_inputs(
    draft: dict[str, Any], bundle: ReplayBundle, analysis: AnalysisContext
) -> Pass2ReplayInputs:
    """Rebuild the candidates, goal causes and stoppage intervals the live Pass 2 received.

    Args:
        draft: The finished run's draft JSON.
        bundle: The replay bundle of the same run's debug directory.
        analysis: Analysis context built from the run's snapshot.

    Raises:
        Pass2ReplayError: When the draft and bundle belong to different runs, an artifact the
            reconstruction needs is missing, or a draft event cannot be traced to a candidate.
    """
    validate_draft(draft)
    source_job_id = _require_same_run(draft, bundle)
    context = _rebuild_context(draft, bundle, analysis)
    items: list[dict[str, Any]] = draft.get(_KEY_EVENTS, [])
    candidates = [_rebuild_candidate(item, context) for item in items]
    return Pass2ReplayInputs(
        candidates=candidates,
        lead_to_goal_causes=frozenset(
            index for index, item in enumerate(items) if item.get("isLeadToGoal")
        ),
        stoppage_intervals=_stoppage_intervals(draft, bundle),
        source_job_id=source_job_id,
    )


def _require_same_run(draft: Mapping[str, Any], bundle: ReplayBundle) -> UUID:
    if bundle.stages is None or bundle.merged_candidates is None:
        raise Pass2ReplayError(
            "The replay debug directory needs pass1/merged_candidates.json and "
            "pipeline/stages.json."
        )
    try:
        draft_job = UUID(str(draft.get(_KEY_JOB_ID)))
    except ValueError as exc:
        raise Pass2ReplayError("The draft has no valid jobId.") from exc
    if draft_job != bundle.stages.job_id:
        raise Pass2ReplayError(
            f"The draft is job {draft_job}, but the replay debug directory holds job "
            f"{bundle.stages.job_id}."
        )
    return draft_job


def _rebuild_context(
    draft: Mapping[str, Any], bundle: ReplayBundle, analysis: AnalysisContext
) -> _RebuildContext:
    assert bundle.stages is not None
    assert bundle.merged_candidates is not None
    orientation = (draft.get("diagnostics") or {}).get("orientation") or {}
    verdicts = bundle.verdicts.verdicts if bundle.verdicts is not None else []
    causes = bundle.goal_causes.goal_causes if bundle.goal_causes is not None else []
    return _RebuildContext(
        analysis=analysis,
        catalog={d.event_definition_id: d for d in analysis.event_catalog},
        candidate_by_event_id={
            str(event_id): key for key, event_id in bundle.stages.draft_event_ids.items()
        },
        merged={record.candidate_id: record for record in bundle.merged_candidates.candidates},
        verdicts={
            record.subject_id: record
            for record in verdicts
            if record.item_kind == "event" and record.subject_id
        },
        goal_causes={record.cause_id: record for record in causes if record.cause_id},
        defended_side_by_period=orientation.get("defendedSideByPeriod") or {},
    )


def _rebuild_candidate(item: dict[str, Any], context: _RebuildContext) -> Pass1EventCandidate:
    candidate_key = context.candidate_by_event_id.get(str(item.get(_KEY_ID)))
    if candidate_key is None or candidate_key == UNTRACKED_ID:
        raise Pass2ReplayError(
            f"Draft event {item.get(_KEY_ID)} has no candidate id in pipeline/stages.json."
        )
    if candidate_key.startswith(_GOAL_CAUSE_ID_PREFIX):
        return _created_cause(item, candidate_key, context)
    record = context.merged.get(candidate_key)
    if record is None:
        raise Pass2ReplayError(f"Candidate {candidate_key} is not in merged_candidates.json.")
    return _merged_candidate(item, record, context)


def _merged_candidate(
    item: dict[str, Any], record: MergedCandidateRecord, context: _RebuildContext
) -> Pass1EventCandidate:
    verdict = _applied_verdict(context.verdicts.get(record.candidate_id))
    candidate = _base_candidate(item, context)
    candidate.cap_color_hint = _cap_color_hint(candidate, record, verdict, context)
    candidate.acting_team = _acting_team(record, verdict)
    candidate.tracked_attack_direction = record.tracked_attack_direction
    candidate.goal_side = record.goal_side
    return candidate


def _created_cause(
    item: dict[str, Any], candidate_key: str, context: _RebuildContext
) -> Pass1EventCandidate:
    """A cause created by goal back-tracking: no merged record, derived from its goal."""
    candidate = _base_candidate(item, context)
    candidate.acting_team = ACTING_TEAM_TRACKED
    candidate.cap_color_hint = context.analysis.profile.expected_actor_cap_color(
        candidate.definition.event_definition_id, context.analysis.tracked_cap_color_hint
    )
    cause = context.goal_causes.get(candidate_key)
    goal = context.merged.get(cause.goal_id) if cause is not None else None
    if goal is None:
        raise Pass2ReplayError(
            f"Goal cause {candidate_key} has no goal in goal_causes.json / merged_candidates.json."
        )
    candidate.tracked_attack_direction = goal.tracked_attack_direction
    return candidate


def _base_candidate(item: dict[str, Any], context: _RebuildContext) -> Pass1EventCandidate:
    definition = context.catalog.get(UUID(str(item["eventDefinitionId"])))
    if definition is None:
        raise Pass2ReplayError(
            f"Event definition {item['eventDefinitionId']} is not in the snapshot."
        )
    period = int(item.get("periodNumber") or 1)
    side = context.defended_side_by_period.get(str(period))
    reasons = _pre_pass2_reasons(item)
    return Pass1EventCandidate(
        video_time_sec=float(item["videoTimeSec"]),
        definition=definition,
        period_number=period,
        actor_bbox_normalized=item.get("actorBboxNormalized"),
        pool_zone_hint=item.get("poolZoneHint"),
        cap_color_hint=None,
        confidence=float(item.get("eventConfidence") or 0.0),
        needs_review=bool(reasons),
        review_reasons=reasons,
        orientation_defended_side=side,  # type: ignore[arg-type]
        orientation_period_number=period if side is not None else None,
        event_id=UUID(str(item[_KEY_ID])),
    )


def _pre_pass2_reasons(item: Mapping[str, Any]) -> list[str]:
    """The draft's review reasons without the ones Pass 2's actor attribution added."""
    return [
        str(reason)
        for reason in item.get("reviewReasons") or []
        if str(reason) not in _PASS2_REASONS
    ]


def _applied_verdict(record: VerdictArtifactRecord | None) -> VerdictArtifactRecord | None:
    """The verdict that changed the candidate, ``None`` when it was left as Pass 1 had it."""
    if record is None or record.status != VerdictStatus.VERDICT or not record.survived:
        return None
    return None if record.verdict == _RETIME_NO_EFFECT else record


def _acting_team(record: MergedCandidateRecord, verdict: VerdictArtifactRecord | None) -> str:
    if verdict is not None and verdict.acting_team not in (None, ACTING_TEAM_UNKNOWN):
        return verdict.acting_team
    return record.acting_team


def _cap_color_hint(
    candidate: Pass1EventCandidate,
    record: MergedCandidateRecord,
    verdict: VerdictArtifactRecord | None,
    context: _RebuildContext,
) -> str | None:
    """Replay the cap hint updates of the verifier, then of the polarity repair."""
    profile = context.analysis.profile
    tracked_hint = context.analysis.tracked_cap_color_hint
    hint = record.cap_color_hint
    definition_id = record.event_definition_id
    if verdict is not None:
        verified_id = verdict.final_event_definition_id or definition_id
        changed = profile.relabel_changes_actor(definition_id, verified_id)
        observed = (verdict.actor_cap_color or "").strip().lower()
        expected = profile.expected_actor_cap_color(verified_id, tracked_hint)
        hint = observed or (expected if (expected or changed) else hint)
        definition_id = verified_id
    final_id = candidate.definition.event_definition_id
    if final_id != definition_id and profile.relabel_changes_actor(definition_id, final_id):
        hint = profile.expected_actor_cap_color(final_id, tracked_hint)
    return hint


def _stoppage_intervals(
    draft: Mapping[str, Any], bundle: ReplayBundle
) -> dict[int, list[Interval]]:
    """Verified stoppages as the live goal linker received them, from the draft's anchors."""
    anchors = draft_anchor_candidates(dict(draft))
    verified = verified_stoppage_starts(bundle.verdicts)
    for anchor in anchors:
        if anchor.type == TimeAnchorType.STOPPAGE_START:
            anchor.verified = round(anchor.video_time_sec, _TIME_DECIMALS) in verified
    return build_stoppage_intervals(anchors, include_unverified_trailing=False)


def build_replay_request(
    snapshot: MatchSnapshot, video_path: Path, job_id: UUID, hints: RuntimeHints
) -> AnalyzeJobRequest:
    """The job request of a replay; ``job_id`` is the new run's id."""
    return AnalyzeJobRequest(
        job_id=job_id,
        match_id=snapshot.match.id,
        tracked_team_id=snapshot.teams.tracked.id,
        video_source=VideoSource(kind="local_path", local_path=str(video_path)),
        match_snapshot=snapshot,
        runtime_hints=hints,
        analysis_options=AnalysisOptions(),
    )


def analysis_for(request: AnalyzeJobRequest) -> AnalysisContext:
    """Analysis context of a replay request."""
    return build_analysis_context(request.match_snapshot, request.runtime_hints)


def draft_video_start(draft: Mapping[str, Any]) -> datetime:
    """The run's video start time, read from the draft's ``videoMetadata``.

    Raises:
        Pass2ReplayError: When the draft carries no valid ``videoStartUtc``.
    """
    raw = (draft.get("videoMetadata") or {}).get("videoStartUtc")
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError as exc:
        raise Pass2ReplayError("The draft has no valid videoMetadata.videoStartUtc.") from exc


def assemble_replay_draft(
    draft: Mapping[str, Any],
    events: Sequence[dict[str, Any]],
    *,
    job_id: UUID,
    notes: Sequence[str],
    timings: Mapping[str, float],
    gemini_usage: dict[str, Any],
    windows_processed: int,
) -> dict[str, Any]:
    """A copy of ``draft`` with the replayed events and the new run's ``jobId``.

    Anchors, video metadata and model metadata are copied verbatim; only the events, the Pass 2
    counters, the timings and the Gemini usage describe the replay. ``playerPresences`` are
    derived from the events, so the source run's presences are dropped rather than left stale.
    """
    replayed = copy.deepcopy(dict(draft))
    replayed[_KEY_JOB_ID] = str(job_id)
    replayed[_KEY_EVENTS] = list(events)
    if "playerPresences" in replayed:
        replayed["playerPresences"] = []
    diagnostics = replayed.setdefault("diagnostics", {})
    resolved = sum(1 for event in events if event.get("matchLineupId") is not None)
    diagnostics["pass2WindowsProcessed"] = windows_processed
    diagnostics["resolvedActorCount"] = resolved
    diagnostics["unresolvedActorCount"] = len(events) - resolved
    diagnostics["warnings"] = [*diagnostics.get("warnings", []), *notes]
    diagnostics["timingsSec"] = {**diagnostics.get("timingsSec", {}), **timings}
    diagnostics["geminiUsage"] = gemini_usage
    return replayed


def check_replay_paths(
    *,
    inputs: Sequence[Path],
    replay_debug_dir: Path,
    debug_dir: Path,
    draft_out: Path,
) -> str | None:
    """Reasons a replay must refuse to start, as an error message; ``None`` when safe.

    Neither output may overwrite an input file, live inside the consumed debug directory, or
    reuse a non-empty debug directory (stale per-event records would mix with the new run).
    """
    source = replay_debug_dir.resolve()
    target = debug_dir.resolve()
    if target == source or source in target.parents or target in source.parents:
        return "--debug-dir must be separate from --replay-debug-dir (it is never modified)."
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        return f"--debug-dir must be a new or empty directory: {target}"
    consumed = {path.resolve() for path in (*inputs, *replay_bundle_paths(source))}
    out = draft_out.resolve()
    if out in consumed or source in out.parents or target in out.parents:
        return "--draft-out must not overwrite an input or sit inside a debug directory."
    if out == target or out in target.parents or out.is_dir():
        return "--draft-out must be a file path, not a directory or the new --debug-dir."
    if out.exists() and any(path.exists() and out.samefile(path) for path in consumed):
        return "--draft-out must not be a hard link to an input."
    return None


@dataclass(frozen=True, slots=True)
class Pass2ReplayPlan:
    """Resolved inputs of one ``replay-pass2`` run."""

    draft: dict[str, Any]
    bundle: ReplayBundle
    video_path: Path
    snapshot: MatchSnapshot
    hints: RuntimeHints
    debug_dir: Path
    skip_ocr: bool


@dataclass(slots=True)
class Pass2ReplayResult:
    """The replayed draft payload and what the run cost."""

    draft: dict[str, Any]
    manifest: Pass2RunManifest
    gemini_usage: GeminiUsageDiagnostics


def execute_pass2_replay(
    plan: Pass2ReplayPlan,
    orchestrator: VideoAnalysisOrchestrator,
    detector: CountingDetector,
    job_id: UUID,
) -> Pass2ReplayResult:
    """Re-run Pass 2 on the rebuilt candidates and assemble the replayed draft.

    The run manifest is written before the first detector call, so even an interrupted run's
    debug directory is bound to ``job_id``; it is rewritten with the detector call count after.
    """
    request = build_replay_request(plan.snapshot, plan.video_path, job_id, plan.hints)
    inputs = rebuild_pass2_inputs(plan.draft, plan.bundle, analysis_for(request))
    manifest = Pass2RunManifest(
        job_id=job_id,
        source_job_id=inputs.source_job_id,
        skip_ocr=plan.skip_ocr,
        event_count=len(inputs.candidates),
    )
    write_manifest(plan.debug_dir, manifest)
    outcome = orchestrator.replay_pass2(
        Pass2ReplayJob(
            video_path=plan.video_path,
            request=request,
            candidates=inputs.candidates,
            video_start_utc=draft_video_start(plan.draft),
            debug_dir=plan.debug_dir,
            lead_to_goal_causes=inputs.lead_to_goal_causes,
            stoppage_intervals=inputs.stoppage_intervals,
            skip_ocr=plan.skip_ocr,
        )
    )
    manifest = manifest.model_copy(update={"detector_calls": detector.call_count})
    write_manifest(plan.debug_dir, manifest)
    note = (
        f"PASS2_REPLAY: job {job_id} re-ran Pass 2 of job {inputs.source_job_id} "
        f"(skipOcr={plan.skip_ocr}, detectorCalls={manifest.detector_calls})."
    )
    replayed = assemble_replay_draft(
        plan.draft,
        [event.model_dump(mode="json", by_alias=True) for event in outcome.events],
        job_id=job_id,
        notes=[note, *outcome.warnings],
        timings=outcome.timings,
        gemini_usage=outcome.gemini_usage.model_dump(mode="json", by_alias=True),
        windows_processed=outcome.windows_processed,
    )
    return Pass2ReplayResult(replayed, manifest, outcome.gemini_usage)
