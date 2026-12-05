"""CLI commands of the Pass 2 rerun workflow (#206): replay-pass2 and render-frame-evidence."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import numpy as np
from pydantic import ValidationError

# Importing the orchestrator first breaks the existing debug <-> pipeline import cycle.
from video_analyzer.pipeline.orchestrator import VideoAnalysisOrchestrator  # isort: skip
from video_analyzer.config import Settings
from video_analyzer.debug.replay_bundle import ReplayBundleError, load_replay_bundle
from video_analyzer.detectors.counting import CountingDetector
from video_analyzer.eval.frame_evidence_overlay import (
    FrameSource,
    OverlayError,
    render_frame_evidence,
)
from video_analyzer.eval.pass2_replay import (
    Pass2ReplayError,
    Pass2ReplayPlan,
    Pass2ReplayResult,
    check_replay_paths,
    execute_pass2_replay,
)
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.pipeline.factory import build_replay_orchestrator
from video_analyzer.schemas.draft import GeminiUsageDiagnostics
from video_analyzer.schemas.request import RuntimeHints
from video_analyzer.snapshot_source import SnapshotSourceError, load_snapshot_file

OrchestratorFactory = Callable[..., tuple[VideoAnalysisOrchestrator, CountingDetector]]
UsageFormatter = Callable[[GeminiUsageDiagnostics], str | None]

_ENV_FILE_HELP = "Path to .env configuration file (default: .env in current directory if present)."
_USAGE_ERROR = 2


def add_pass2_parsers(
    subparsers: argparse._SubParsersAction, pool_roi_type: Callable[[str], Any]
) -> None:
    """Register ``replay-pass2`` and ``render-frame-evidence``."""
    _add_replay_pass2_parser(subparsers, pool_roi_type)
    _add_render_frame_evidence_parser(subparsers)


def _add_replay_pass2_parser(
    subparsers: argparse._SubParsersAction, pool_roi_type: Callable[[str], Any]
) -> None:
    cmd = subparsers.add_parser(
        "replay-pass2",
        help=(
            "Re-run only Pass 2 (detection, scene filter, tracking, time anchoring, actor "
            "matching, crop selection) from a finished run's saved Pass 1 and verifier "
            "artifacts. No Gemini video calls; the Roboflow detector is billed per frame."
        ),
    )
    cmd.add_argument("--draft", required=True, help="The finished run's draft JSON (read only).")
    cmd.add_argument(
        "--replay-debug-dir",
        required=True,
        help="The finished run's --debug-dir with the saved artifacts (read only).",
    )
    cmd.add_argument("--video", required=True, help="Path to the local match video file.")
    cmd.add_argument("--snapshot", required=True, help="MatchSnapshot JSON file of the run.")
    cmd.add_argument(
        "--debug-dir",
        required=True,
        help="NEW empty directory for the rerun's Pass 2 records, overlays and run manifest.",
    )
    cmd.add_argument("--draft-out", required=True, help="Destination of the replayed draft JSON.")
    cmd.add_argument(
        "--skip-ocr",
        action="store_true",
        help="Make no cap OCR (Gemini) calls: actors and frame evidence only, caps unresolved.",
    )
    cmd.add_argument(
        "--starting-gk-cap",
        type=int,
        default=None,
        help="Runtime hint: cap number of the starting goalkeeper (as in the original run).",
    )
    cmd.add_argument("--tracked-cap-color", default=None, help="Runtime hint (as in the run).")
    cmd.add_argument("--opponent-cap-color", default=None, help="Runtime hint (as in the run).")
    cmd.add_argument(
        "--pool-roi", type=pool_roi_type, default=None, help="Runtime hint (as in the run)."
    )
    cmd.add_argument("--env-file", default=None, help=_ENV_FILE_HELP)


def _add_render_frame_evidence_parser(subparsers: argparse._SubParsersAction) -> None:
    cmd = subparsers.add_parser(
        "render-frame-evidence",
        help=(
            "Draw every track id, team class, kept or rejected ball and the Pass 1 and anchored "
            "times of a rerun's frameEvidence, for manual actor-track labelling (fully offline)."
        ),
    )
    cmd.add_argument(
        "--debug-dir", required=True, help="A Pass 2 debug directory (read only, never modified)."
    )
    cmd.add_argument("--out-dir", required=True, help="Directory for the PNG overlays.")
    cmd.add_argument(
        "--video",
        default=None,
        help="Optional video to draw on (local ffmpeg decode, no API calls); else a blank canvas.",
    )
    cmd.add_argument(
        "--events",
        type=_parse_event_indices,
        default=None,
        help="Optional comma-separated 1-based event indices to render (default: all).",
    )


def _parse_event_indices(text: str) -> frozenset[int]:
    try:
        indices = frozenset(int(part) for part in text.split(",") if part.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected comma-separated integers.") from exc
    if not indices or min(indices) < 1:
        raise argparse.ArgumentTypeError("event indices are 1-based.")
    return indices


def run_render_frame_evidence(args: argparse.Namespace) -> int:
    """Render the overlays; returns the process exit code."""
    video = Path(args.video).resolve() if args.video else None
    if video is not None and not video.is_file():
        print(f"Error: video file not found: {video}", file=sys.stderr)
        return _USAGE_ERROR
    try:
        report = render_frame_evidence(
            Path(args.debug_dir),
            Path(args.out_dir),
            frame_source=_video_frame_source(video) if video else None,
            events=args.events,
        )
    except OverlayError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return _USAGE_ERROR
    for index, reason in sorted(report.skipped.items()):
        print(f"Skipped event {index}: {reason}")
    print(f"Wrote {len(report.written)} overlay image(s) to {Path(args.out_dir).resolve()}")
    return 0


def _video_frame_source(video: Path) -> FrameSource:
    client = FFmpegClient()

    def source(time_sec: float, width: int, height: int) -> np.ndarray | None:
        return client.extract_frame_at(video, time_sec, width, height)

    return source


def run_replay_pass2(
    args: argparse.Namespace,
    settings: Settings,
    usage_formatter: UsageFormatter,
    factory: OrchestratorFactory = build_replay_orchestrator,
) -> int:
    """Run the Pass 2 replay; returns the process exit code."""
    plan = _build_plan(args)
    if isinstance(plan, str):
        print(f"Error: {plan}", file=sys.stderr)
        return _USAGE_ERROR
    orchestrator, detector = factory(settings, skip_ocr=plan.skip_ocr)
    job_id = uuid4()
    try:
        result = execute_pass2_replay(plan, orchestrator, detector, job_id)
    except (Pass2ReplayError, KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay Pass 2: {exc}", file=sys.stderr)
        return _USAGE_ERROR
    _write_draft(Path(args.draft_out), result.draft)
    _print_summary(plan, result, job_id, Path(args.draft_out), usage_formatter)
    return 0


def _build_plan(args: argparse.Namespace) -> Pass2ReplayPlan | str:
    """Validate every input and output path, then load the artifacts; an error string on failure."""
    inputs = tuple(Path(path).resolve() for path in (args.draft, args.snapshot, args.video))
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    debug_dir = Path(args.debug_dir)
    problem = check_replay_paths(
        inputs=inputs,
        replay_debug_dir=Path(args.replay_debug_dir),
        debug_dir=debug_dir,
        draft_out=Path(args.draft_out),
    )
    if problem is not None:
        return problem
    try:
        return Pass2ReplayPlan(
            draft=json.loads(inputs[0].read_text(encoding="utf-8")),
            bundle=load_replay_bundle(Path(args.replay_debug_dir)),
            video_path=inputs[2],
            snapshot=load_snapshot_file(inputs[1]),
            hints=_runtime_hints(args),
            debug_dir=debug_dir.resolve(),
            skip_ocr=args.skip_ocr,
        )
    except (OSError, ValueError, ReplayBundleError, SnapshotSourceError, ValidationError) as exc:
        return f"cannot load the replay inputs: {exc}"


def _runtime_hints(args: argparse.Namespace) -> RuntimeHints:
    return RuntimeHints(
        tracked_cap_color_hint=args.tracked_cap_color,
        opponent_cap_color_hint=args.opponent_cap_color,
        starting_goalkeeper_cap_number=args.starting_gk_cap,
        pool_roi=args.pool_roi,
    )


def _write_draft(path: Path, draft: dict[str, Any]) -> None:
    path = path.resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(draft, indent=2, allow_nan=False), encoding="utf-8")


def _print_summary(
    plan: Pass2ReplayPlan,
    result: Pass2ReplayResult,
    job_id: UUID,
    draft_out: Path,
    usage_formatter: UsageFormatter,
) -> None:
    manifest = result.manifest
    print(
        f"Replayed draft saved to {draft_out.resolve()} (jobId={job_id}, "
        f"events={manifest.event_count}, skipOcr={plan.skip_ocr})."
    )
    print(f"Detector (Roboflow) calls: {manifest.detector_calls}")
    usage = usage_formatter(result.gemini_usage)
    print(usage if usage is not None else "Gemini OCR calls: 0")
