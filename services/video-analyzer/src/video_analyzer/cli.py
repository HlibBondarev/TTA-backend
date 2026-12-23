"""Local CLI runner for testing the hybrid video analysis pipeline and serving the API."""

from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import uvicorn
from pydantic import ValidationError

from video_analyzer.cli_cap_ocr import COMMAND_NAME as BENCHMARK_CAP_OCR_COMMAND
from video_analyzer.cli_cap_ocr import add_cap_ocr_parser, run_benchmark_cap_ocr
from video_analyzer.cli_goal_causes import (
    REPLAY_GOAL_CAUSES_COMMAND,
    add_replay_goal_causes_parser,
    run_replay_goal_causes,
)
from video_analyzer.cli_pass2 import (
    add_pass2_parsers,
    run_render_frame_evidence,
    run_replay_pass2,
)
from video_analyzer.cli_protocol import (
    PARSE_PROTOCOL_COMMAND,
    add_parse_protocol_parser,
    run_parse_protocol,
)
from video_analyzer.cli_studio import (
    STUDIO_CROP_COMMAND,
    STUDIO_STITCH_COMMAND,
    add_studio_parsers,
    run_studio_crop,
    run_studio_stitch,
)
from video_analyzer.config import Settings
from video_analyzer.eval.actor_gate_replay import (
    PASS2_RECORD_GLOB,
    ActorGateReplay,
    gated_draft,
    load_pass2_records,
    replay_actor_gates,
)
from video_analyzer.eval.actor_refinement_replay import (
    BALL_FILTER_MODES,
    BALL_FILTER_NONE,
    ActorRefinementReplay,
    BallFilterComparison,
    compare_ball_filter,
    replay_actor_refinement,
    static_ball_filter,
)
from video_analyzer.eval.actor_track_labels import (
    ActorTrackScore,
    load_actor_track_labels,
    require_matching_run,
    score_actor_tracks,
)
from video_analyzer.eval.anchor_replay import (
    AnchorReplay,
    artifact_end_judgements,
    replay_anchor_refinement,
)
from video_analyzer.eval.duplicate_replay import (
    DuplicateReplay,
    artifact_conflict_groups,
    artifact_goal_sides,
    replay_duplicates,
)
from video_analyzer.eval.full_match import (
    MatchMode,
    available_match_modes,
    evaluate_full_match,
    format_full_match_report,
)
from video_analyzer.eval.goal_link_replay import (
    DraftGoalLinkReplay,
    TruthGoalLinkReplay,
    replay_draft_goal_links,
    replay_truth_goal_links,
)
from video_analyzer.eval.goal_stoppage_replay import (
    ACTION_KEPT,
    DEFAULT_ASSUMED_DROP_CONFIDENCE,
    GoalStoppageReplay,
    ReplayedGoal,
    replay_clip_budget,
    replay_goal_stoppages,
)
from video_analyzer.eval.goalkeeper_replay import GoalkeeperReplay, replay_goalkeepers
from video_analyzer.eval.guardrail_replay import (
    DEFAULT_MIN_CAP_CONFIDENCE,
    GuardrailReplay,
    replay_guardrails,
)
from video_analyzer.eval.ocr_roster_replay import RosterReplay, replay_ocr_roster
from video_analyzer.eval.orientation_replay import (
    OrientationReplay,
    hinted_orientation,
    oracle_period1_defended_side,
    replay_orientation,
)
from video_analyzer.eval.pass2_run import PASS2_RUN_MANIFEST_NAME, read_manifest
from video_analyzer.eval.period_replay import (
    PeriodReplay,
    oracle_boundary_anchors,
    replay_period_segmentation,
    rules_for_replay,
)
from video_analyzer.eval.schema import (
    EvalDraft,
    FullMatchGroundTruth,
    GroundTruthLabels,
    parse_labels,
)
from video_analyzer.eval.scoring import DEFAULT_TOLERANCE_SEC, evaluate_draft, format_report
from video_analyzer.logging_utils import configure_safe_http_logging
from video_analyzer.pipeline.factory import build_default_orchestrator
from video_analyzer.schemas.draft import GeminiUsageDiagnostics
from video_analyzer.schemas.request import (
    AnalysisOptions,
    AnalyzeJobRequest,
    FinalScoreHint,
    MatchSnapshot,
    RuntimeHints,
    VideoSource,
)
from video_analyzer.snapshot_source import SnapshotSourceError, fetch_snapshot, load_snapshot_file
from video_analyzer.sport.context import ensure_starting_goalkeeper_hint
from video_analyzer.sport.profile import (
    SportProfile,
    UnsupportedSnapshotError,
    WaterPoloProfile,
    resolve_sport_profile,
)
from video_analyzer.verifier.models import FINAL_SCORE_MISMATCH_REASON

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import VerdictsArtifact

_GOAL_SIDES: tuple[str, ...] = ("left", "right")
_POOL_ROI_POINT_SEPARATOR = ";"
_POOL_ROI_COORDINATE_SEPARATOR = ","
_FINAL_SCORE = re.compile(r"\s*(\d+)\s*[-:]\s*(\d+)\s*", re.ASCII)


def _parse_pool_roi(text: str) -> list[tuple[float, float]]:
    """Parse ``'x1,y1;x2,y2;...'`` into points; range checks belong to ``RuntimeHints``.

    Raises:
        argparse.ArgumentTypeError: When a point is not two comma-separated numbers.
    """
    points: list[tuple[float, float]] = []
    for raw_point in text.split(_POOL_ROI_POINT_SEPARATOR):
        parts = [part.strip() for part in raw_point.split(_POOL_ROI_COORDINATE_SEPARATOR)]
        try:
            x, y = (float(part) for part in parts)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(
                f"invalid pool ROI point {raw_point.strip()!r}: expected 'x,y'."
            ) from exc
        points.append((x, y))
    return points


def _parse_final_score(text: str) -> FinalScoreHint:
    """Parse ``TRACKED-OPPONENT`` or ``TRACKED:OPPONENT`` goals, e.g. ``5-7``.

    Raises:
        argparse.ArgumentTypeError: When the text is not two non-negative integers.
    """
    match = _FINAL_SCORE.fullmatch(text)
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid final score {text!r}: expected TRACKED-OPPONENT goals, e.g. '5-7' or '5:7'."
        )
    return FinalScoreHint(tracked=int(match.group(1)), opponent=int(match.group(2)))


def _add_final_score_argument(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--final-score",
        type=_parse_final_score,
        default=None,
        metavar="TRACKED-OPPONENT",
        help=(
            "Optional known final score, tracked team first (e.g. 5-7 or 5:7). When more goals "
            "of one team are detected, all of its goals are flagged FINAL_SCORE_MISMATCH for "
            "review; no goal is ever dropped."
        ),
    )


_DRAFT_HELP = "Path to a generated draft JSON file."
_REPLAY_SUMMARY_HELP = "Optional path to write the replay summary JSON."
_DISTINCT_OUTPUTS_ERROR = "--draft-out and --json-out must be different files."
_TOLERANCE_ERROR = "--tolerance-sec must be a non-negative number."
_DEBUG_DIR_HELP = "The draft run's --debug-dir holding the event_NNN_pass2.json records."


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tta-video-analyzer",
        description="TTA Water Polo hybrid two-pass video analysis CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    analyze_cmd = subparsers.add_parser(
        "analyze",
        help="Analyze a local video file and write the TTA draft JSON output.",
    )
    analyze_cmd.add_argument("--video", required=True, help="Path to local match video file.")
    analyze_cmd.add_argument(
        "--snapshot",
        default=None,
        help=(
            "Path to a MatchSnapshot JSON file, i.e. a saved analysis-snapshot response "
            "(see sample_snapshots/waterpolo_default_snapshot.json). "
            "Mutually exclusive with --match-id/--team-id."
        ),
    )
    analyze_cmd.add_argument(
        "--match-id",
        type=UUID,
        default=None,
        help="Fetch the snapshot over HTTP for this match (requires --team-id).",
    )
    analyze_cmd.add_argument(
        "--team-id",
        type=UUID,
        default=None,
        help="Tracked team id for the HTTP snapshot fetch (requires --match-id).",
    )
    analyze_cmd.add_argument(
        "--api-base-url",
        default=None,
        help="TTA .NET API base URL for the HTTP fetch (default: TTA_API_BASE_URL setting).",
    )
    analyze_cmd.add_argument(
        "--tracked-cap-color",
        default=None,
        help="Optional runtime hint: cap color of the tracked team (not part of the snapshot).",
    )
    analyze_cmd.add_argument(
        "--opponent-cap-color",
        default=None,
        help="Optional runtime hint: cap color of the opponent team (not part of the snapshot).",
    )
    analyze_cmd.add_argument(
        "--period1-defended-side",
        choices=_GOAL_SIDES,
        default=None,
        help=(
            "Optional runtime hint: goal the tracked team defends in period 1. Authoritative for "
            "the match orientation; later periods follow the sport's end-swap rule."
        ),
    )
    analyze_cmd.add_argument(
        "--starting-gk-cap",
        type=int,
        default=None,
        help=(
            "Optional runtime hint: cap number of the starting goalkeeper. With two or more "
            "goalkeepers it ranks that goalkeeper first for conceded goals and saves and "
            "resolves it in review (never auto-confirmed); it must match a goalkeeper lineup "
            "entry."
        ),
    )
    analyze_cmd.add_argument(
        "--pool-roi",
        type=_parse_pool_roi,
        default=None,
        help=(
            "Optional runtime hint: pool polygon as normalized 'x1,y1;x2,y2;x3,y3;...' points "
            "(fractions of the frame). Replaces the Pass 2 water-color mask; fixed cameras only."
        ),
    )
    _add_final_score_argument(analyze_cmd)
    analyze_cmd.add_argument(
        "--out",
        required=True,
        help="Destination path for the generated TTA draft JSON file.",
    )
    analyze_cmd.add_argument(
        "--video-start-utc",
        default=None,
        help="Optional ISO-8601 UTC start timestamp of the recording (e.g. 2026-11-23T15:00:00Z).",
    )
    analyze_cmd.add_argument(
        "--debug-dir",
        default=None,
        help="Optional directory to save Pass 2 keyframe annotations and cap crop contact sheets.",
    )
    analyze_cmd.add_argument(
        "--skip-pass2",
        action="store_true",
        help="Run Pass 1 VLM detection only (skip Pass 2 tracking and cap recognition).",
    )
    analyze_cmd.add_argument(
        "--generate-presences",
        action="store_true",
        help="Opt in to generating closed playerPresence intervals for visually resolved players.",
    )
    analyze_cmd.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file (default: .env in current directory if present).",
    )

    serve_cmd = subparsers.add_parser(
        "serve",
        help="Start the internal FastAPI microservice.",
    )
    serve_cmd.add_argument("--host", default=None, help="Bind host (overrides SERVICE_HOST).")
    serve_cmd.add_argument(
        "--port", type=int, default=None, help="Bind port (overrides SERVICE_PORT)."
    )
    serve_cmd.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file (default: .env in current directory if present).",
    )

    evaluate_cmd = subparsers.add_parser(
        "evaluate",
        help="Score a generated draft against ground-truth labels (fully offline, no API calls).",
    )
    evaluate_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    evaluate_cmd.add_argument(
        "--labels",
        required=True,
        help=(
            "Path to a labels JSON file: clip format (see eval_labels/sample_labels.example.json) "
            'or full-match ground truth (schemaVersion "1.0-ground-truth").'
        ),
    )
    evaluate_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Max time difference for an event/anchor match (default {DEFAULT_TOLERANCE_SEC:g}).",
    )
    evaluate_cmd.add_argument(
        "--match-mode",
        choices=[mode.value for mode in MatchMode],
        default=None,
        help=(
            "Full-match ground truth only: 'mapped' uses the coach's draftEventId mapping, "
            "'time' matches greedily by time, same event type first. Default: both when the "
            "mapping resolves, else time."
        ),
    )
    evaluate_cmd.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the full JSON report.",
    )

    _add_replay_periods_parser(subparsers)
    _add_replay_anchors_parser(subparsers)
    _add_replay_orientation_parser(subparsers)
    _add_replay_goal_links_parser(subparsers)
    _add_replay_actor_gates_parser(subparsers)
    _add_replay_guardrails_parser(subparsers)
    _add_replay_actor_refinement_parser(subparsers)
    _add_replay_goalkeepers_parser(subparsers)
    _add_replay_goal_stoppages_parser(subparsers)
    _add_replay_duplicates_parser(subparsers)
    _add_replay_ocr_roster_parser(subparsers)
    add_replay_goal_causes_parser(subparsers)
    add_pass2_parsers(subparsers, _parse_pool_roi)
    add_cap_ocr_parser(subparsers)
    add_parse_protocol_parser(subparsers)
    add_studio_parsers(subparsers)

    return parser


def _add_replay_ocr_roster_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-ocr-roster",
        help=(
            "Re-parse the persisted OCR rawResponse of each Pass 2 record with the event-role "
            "cap roster (goalkeeper caps off field events) and compare before and after "
            "(fully offline, no API calls)."
        ),
    )
    replay_cmd.add_argument("--debug-dir", required=True, help=_DEBUG_DIR_HELP)
    replay_cmd.add_argument(
        "--snapshot", required=True, help="MatchSnapshot JSON whose lineup supplies the roles."
    )
    replay_cmd.add_argument(
        "--min-cap-confidence",
        type=float,
        default=DEFAULT_MIN_CAP_CONFIDENCE,
        help=f"Confidence of a confident resolution (default {DEFAULT_MIN_CAP_CONFIDENCE}).",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_duplicates_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-duplicates",
        help=(
            "Re-apply the post-verification near-duplicate suppression to an existing draft "
            "(fully offline, no API calls)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out", required=True, help="Path for the suppressed draft JSON file."
    )
    replay_cmd.add_argument(
        "--debug-dir",
        default=None,
        help=(
            "The draft run's --debug-dir: its Pass 1 label-conflict groups gate the Save/Steal "
            "pair (without it a Save/Steal pair is always kept)."
        ),
    )
    replay_cmd.add_argument(
        "--period1-defended-side",
        choices=_GOAL_SIDES,
        default=None,
        help="Goal the tracked team defends in period 1 (default: the draft's own orientation).",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_goal_stoppages_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-goal-stoppages",
        help=(
            "Drop or flag a draft's goals whose own stoppage the verifier rejected, was too "
            "short or is missing, sort the events by time, estimate the verifier clip budget, "
            "and score the goals against a full-match ground truth (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--debug-dir",
        default=None,
        help=(
            "The draft run's --debug-dir: its verifier verdicts supply the stoppage judgements "
            "(without it they are rebuilt from the draft's anchors and warnings) and the "
            "stoppage reasons and confirmed ends (without them a short stoppage only sends its "
            "goal to review)."
        ),
    )
    replay_cmd.add_argument(
        "--assumed-drop-confidence",
        type=float,
        default=DEFAULT_ASSUMED_DROP_CONFIDENCE,
        help=(
            "Confidence given to a stoppage drop rebuilt from a draft warning, which does not "
            f"record it (default {DEFAULT_ASSUMED_DROP_CONFIDENCE})."
        ),
    )
    replay_cmd.add_argument(
        "--labels", default=None, help="Full-match ground truth used to score the goals."
    )
    replay_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Time tolerance against the labels (default {DEFAULT_TOLERANCE_SEC}).",
    )
    _add_final_score_argument(replay_cmd)
    replay_cmd.add_argument(
        "--draft-out", default=None, help="Optional path for the cross-checked draft."
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_goalkeepers_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-goalkeepers",
        help=(
            "Re-attribute a draft's conceded goals and saves from the goalkeeper role and score "
            "them against a full-match ground truth (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--snapshot", required=True, help="MatchSnapshot JSON whose lineup supplies the roles."
    )
    replay_cmd.add_argument(
        "--starting-gk-cap",
        type=int,
        default=None,
        help=(
            "Starting goalkeeper cap, ranked first and resolved in review (must match a "
            "goalkeeper lineup entry)."
        ),
    )
    replay_cmd.add_argument(
        "--labels", default=None, help="Full-match ground truth used to score the rows."
    )
    replay_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Time tolerance against the labels (default {DEFAULT_TOLERANCE_SEC}).",
    )
    replay_cmd.add_argument(
        "--draft-out", default=None, help="Optional path for the re-attributed draft."
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_goal_links_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-goal-links",
        help=(
            "Re-derive isLeadToGoal on a draft whose periods are already chronological, and/or "
            "on the ground-truth events and anchors (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", default=None, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out", default=None, help="Path for the relinked draft JSON file (needs --draft)."
    )
    replay_cmd.add_argument(
        "--labels",
        default=None,
        help="Full-match ground truth: replays the linker on its events and anchors.",
    )
    replay_cmd.add_argument(
        "--debug-dir",
        default=None,
        help=(
            "The draft run's --debug-dir: its verifier verdicts tell which StoppageStart anchors "
            "were verified (without it every start is replayed as unverified)."
        ),
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_actor_gates_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-actor-gates",
        help=(
            "Re-evaluate the Pass 2 auto-confirm gates on a draft's auto-confirms from its "
            "Pass 2 debug JSON, and score them against a full-match ground truth (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out",
        default=None,
        help="Optional path for the gated draft (blocked auto-confirms sent to review).",
    )
    replay_cmd.add_argument(
        "--debug-dir",
        required=True,
        help=_DEBUG_DIR_HELP,
    )
    replay_cmd.add_argument(
        "--labels", default=None, help="Full-match ground truth used to judge each auto-confirm."
    )
    replay_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Time tolerance against the labels (default {DEFAULT_TOLERANCE_SEC}).",
    )
    replay_cmd.add_argument(
        "--min-actor-margin",
        type=float,
        default=None,
        help="Enable the optional LOW_ACTOR_MARGIN gate with this threshold (default off).",
    )
    side = replay_cmd.add_mutually_exclusive_group()
    side.add_argument(
        "--period1-defended-side",
        choices=("left", "right"),
        default=None,
        help="Goal the tracked team defends in period 1, for the goal-side gate.",
    )
    side.add_argument(
        "--oracle-orientation",
        action="store_true",
        help="Take the period-1 defended side from --labels.",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_guardrails_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-guardrails",
        help=(
            "Replay the #207 SHOT_DIRECTION_INCONSISTENT and ASSIST_SAME_AS_SCORER guardrails "
            "on a run's Pass 2 debug JSON (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--debug-dir",
        required=True,
        help=_DEBUG_DIR_HELP,
    )
    replay_cmd.add_argument(
        "--labels", default=None, help="Full-match ground truth marking the real shots."
    )
    replay_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Time tolerance against the labels (default {DEFAULT_TOLERANCE_SEC}).",
    )
    replay_cmd.add_argument(
        "--refined",
        action="store_true",
        help="Use the #183 refined picks recomputed from the per-frame evidence.",
    )
    replay_cmd.add_argument(
        "--ball-filter",
        choices=BALL_FILTER_MODES,
        default=BALL_FILTER_NONE,
        help="'static' removes world-static ball clutter (#204) from pre-#204 records first.",
    )
    replay_cmd.add_argument(
        "--min-cap-confidence",
        type=float,
        default=DEFAULT_MIN_CAP_CONFIDENCE,
        help=f"Cap readings below this are unresolved (default {DEFAULT_MIN_CAP_CONFIDENCE}).",
    )
    side = replay_cmd.add_mutually_exclusive_group()
    side.add_argument(
        "--period1-defended-side",
        choices=("left", "right"),
        default=None,
        help="Goal the tracked team defends in period 1, for the shot direction.",
    )
    side.add_argument(
        "--oracle-orientation",
        action="store_true",
        help="Take the period-1 defended side from --labels.",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_actor_refinement_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-actor-refinement",
        help=(
            "Re-run the #183 refined actor matching on the per-frame evidence persisted in a "
            "run's Pass 2 debug JSON and compare it with the single-frame picks (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--debug-dir",
        required=True,
        help=_DEBUG_DIR_HELP,
    )
    replay_cmd.add_argument(
        "--labels", default=None, help="Full-match ground truth used to score picks and times."
    )
    replay_cmd.add_argument(
        "--tolerance-sec",
        type=float,
        default=DEFAULT_TOLERANCE_SEC,
        help=f"Time tolerance against the labels (default {DEFAULT_TOLERANCE_SEC}).",
    )
    replay_cmd.add_argument(
        "--ball-filter",
        choices=BALL_FILTER_MODES,
        default=BALL_FILTER_NONE,
        help=(
            "Filter the persisted ball samples before refinement (#204). 'static' removes "
            "world-static clutter (cones, trees) and reports the metrics before and after."
        ),
    )
    replay_cmd.add_argument(
        "--actor-labels",
        default=None,
        help=(
            "Local actor-track labels (eval_labels/full_match_actor_tracks.json) of a "
            "replay-pass2 run: reports the OCR-free baseline and refined top-1. Refused unless "
            "its jobId is the draft's (and the --debug-dir run manifest's)."
        ),
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_orientation_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-orientation",
        help=(
            "Re-apply the match orientation and the deterministic polarity repair to an existing "
            "draft (fully offline, no API calls)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out", required=True, help="Path for the repaired draft JSON file."
    )
    replay_cmd.add_argument(
        "--labels",
        default=None,
        help="Full-match ground truth; required by --oracle-orientation and --oracle-periods.",
    )
    side = replay_cmd.add_mutually_exclusive_group(required=True)
    side.add_argument(
        "--period1-defended-side",
        choices=_GOAL_SIDES,
        default=None,
        help="Goal the tracked team defends in period 1 (as the runtime hint).",
    )
    side.add_argument(
        "--oracle-orientation",
        action="store_true",
        help="Take the period-1 defended goal from the ground truth.",
    )
    replay_cmd.add_argument(
        "--snapshot",
        default=None,
        help=(
            "Optional MatchSnapshot JSON whose event catalog supplies the relabel targets, as in "
            "the live pipeline (otherwise only definitions present in the draft are used)."
        ),
    )
    replay_cmd.add_argument(
        "--oracle-periods",
        action="store_true",
        help="First re-segment periods with the labelled PeriodStart/PeriodEnd pairs.",
    )
    replay_cmd.add_argument(
        "--periods-count", type=int, default=4, help="Regular periods of the match (default 4)."
    )
    replay_cmd.add_argument(
        "--period-minutes",
        type=float,
        default=8.0,
        help="Nominal period duration in minutes (default 8).",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_anchors_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-anchors",
        help=(
            "Re-apply stoppage plausibility and first-touch PeriodStart timing to a draft whose "
            "periods are already chronological, e.g. after replay-periods (fully offline)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out", required=True, help="Path for the refined draft JSON file."
    )
    replay_cmd.add_argument(
        "--labels",
        default=None,
        help="Full-match ground truth; adds the PeriodStart error against the first ball touch.",
    )
    replay_cmd.add_argument(
        "--debug-dir",
        default=None,
        help=(
            "The draft run's --debug-dir: its verifier verdicts remove inferred stoppages whose "
            "dropped StoppageEnd the verifier judged live play."
        ),
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def _add_replay_periods_parser(subparsers: argparse._SubParsersAction) -> None:
    replay_cmd = subparsers.add_parser(
        "replay-periods",
        help=(
            "Re-run chronological period segmentation on an existing draft "
            "(fully offline, no API calls)."
        ),
    )
    replay_cmd.add_argument("--draft", required=True, help=_DRAFT_HELP)
    replay_cmd.add_argument(
        "--draft-out", required=True, help="Path for the re-segmented draft JSON file."
    )
    replay_cmd.add_argument(
        "--labels",
        default=None,
        help="Full-match ground truth; required for --oracle and used to pick the sport profile.",
    )
    replay_cmd.add_argument(
        "--oracle",
        action="store_true",
        help="Replace the draft anchors with the labelled PeriodStart/PeriodEnd pairs.",
    )
    replay_cmd.add_argument(
        "--periods-count", type=int, default=4, help="Regular periods of the match (default 4)."
    )
    replay_cmd.add_argument(
        "--period-minutes",
        type=float,
        default=8.0,
        help="Nominal period duration in minutes (default 8).",
    )
    replay_cmd.add_argument("--json-out", default=None, help=_REPLAY_SUMMARY_HELP)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Offline scoring and replays need no settings, API keys, or .env file.
    offline_runner = _OFFLINE_COMMANDS.get(args.command)
    if offline_runner is not None:
        return offline_runner(args)

    # Loads settings itself, and only for paid Gemini variants: its free modes need no .env.
    if args.command == BENCHMARK_CAP_OCR_COMMAND:
        return run_benchmark_cap_ocr(args, _load_settings)

    settings = _load_settings(args.env_file)
    if settings is None:
        return 2

    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    configure_safe_http_logging()

    if args.command == "serve":
        from video_analyzer.api.app import create_app

        application = create_app(settings=settings)
        uvicorn.run(
            application,
            host=args.host or settings.service_host,
            port=args.port or settings.service_port,
        )
        return 0

    if args.command == "analyze":
        return _run_analyze(args, settings)

    if args.command == "replay-pass2":
        return run_replay_pass2(args, settings, _format_gemini_usage_summary)

    studio_runner = _STUDIO_COMMANDS.get(args.command)
    if studio_runner is not None:
        return studio_runner(args, settings)

    parser.print_help()
    return 1


def _load_settings(env_file: str | None) -> Settings | None:
    """Settings from ``--env-file`` (``None`` when it is missing), else from ``./.env``."""
    if env_file is None:
        default_env = Path(".env")
        return Settings(_env_file=default_env) if default_env.is_file() else Settings()
    raw_env = env_file.strip()
    env_path = Path(raw_env)
    if not raw_env or not env_path.is_file():
        print(f"Error: env file not found: {env_file}", file=sys.stderr)
        return None
    return Settings(_env_file=env_path)


def _run_evaluate(args: argparse.Namespace) -> int:
    draft_path = Path(args.draft).resolve()
    labels_path = Path(args.labels).resolve()
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        print("Error: --tolerance-sec must be a finite, non-negative number.", file=sys.stderr)
        return 2
    for label, path in (("draft", draft_path), ("labels", labels_path)):
        if not path.is_file():
            print(f"Error: {label} file not found: {path}", file=sys.stderr)
            return 2

    try:
        draft = EvalDraft.model_validate_json(draft_path.read_text(encoding="utf-8"))
        labels = parse_labels(labels_path.read_text(encoding="utf-8"))
    except ValueError as exc:  # pydantic.ValidationError and JSON decode errors
        print(f"Error: invalid draft or labels file: {exc}", file=sys.stderr)
        return 2

    if isinstance(labels, FullMatchGroundTruth):
        return _evaluate_full_match(args, draft, labels)
    return _evaluate_clip(args, draft, labels)


def _evaluate_clip(args: argparse.Namespace, draft: EvalDraft, labels: GroundTruthLabels) -> int:
    if args.match_mode == MatchMode.MAPPED:
        print("Error: --match-mode mapped needs full-match ground truth.", file=sys.stderr)
        return 2
    report = evaluate_draft(draft, labels, tolerance_sec=args.tolerance_sec)
    print(format_report(report, clip_id=labels.clip_id))
    return _write_json_report(
        args.json_out, {"clipId": labels.clip_id, **report.to_dict()}, _input_paths(args)
    )


def _evaluate_full_match(
    args: argparse.Namespace, draft: EvalDraft, truth: FullMatchGroundTruth
) -> int:
    modes = [MatchMode(args.match_mode)] if args.match_mode else available_match_modes(draft, truth)
    try:
        reports = [
            evaluate_full_match(draft, truth, tolerance_sec=args.tolerance_sec, match_mode=mode)
            for mode in modes
        ]
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print("\n\n".join(format_full_match_report(report, truth.label_id) for report in reports))
    payload = {
        "labels": truth.label_id,
        "toleranceSec": args.tolerance_sec,
        "reports": {report.match_mode: report.to_dict() for report in reports},
    }
    return _write_json_report(args.json_out, payload, _input_paths(args))


def _run_replay_periods(args: argparse.Namespace) -> int:
    draft_path = Path(args.draft).resolve()
    labels_path = Path(args.labels).resolve() if args.labels else None
    if args.oracle and labels_path is None:
        print("Error: --oracle needs --labels.", file=sys.stderr)
        return 2
    if args.periods_count < 1 or not math.isfinite(args.period_minutes) or args.period_minutes <= 0:
        print("Error: --periods-count and --period-minutes must be positive.", file=sys.stderr)
        return 2
    inputs = tuple(path for path in (draft_path, labels_path) if path is not None)
    for path in inputs:
        if not path.is_file():
            print(f"Error: input file not found: {path}", file=sys.stderr)
            return 2
    if args.json_out is not None and _same_destination(args.draft_out, args.json_out):
        print(f"Error: {_DISTINCT_OUTPUTS_ERROR}", file=sys.stderr)
        return 2
    try:
        draft = json.loads(draft_path.read_text(encoding="utf-8"))
        truth = _load_full_match_truth(labels_path)
        rules = rules_for_replay(_replay_profile(truth), args.periods_count, args.period_minutes)
        anchors = oracle_boundary_anchors(truth) if args.oracle and truth else None
        replay = replay_period_segmentation(draft, rules, anchors)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay period segmentation: {exc}", file=sys.stderr)
        return 2
    print(_format_period_replay(replay, oracle=args.oracle))
    status = _write_json_report(args.draft_out, replay.draft, inputs)
    if status != 0:
        return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _run_replay_anchors(args: argparse.Namespace) -> int:
    inputs = tuple(Path(path).resolve() for path in (args.draft, args.labels) if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        print(f"Error: input file not found: {missing}", file=sys.stderr)
        return 2
    if args.json_out is not None and _same_destination(args.draft_out, args.json_out):
        print(f"Error: {_DISTINCT_OUTPUTS_ERROR}", file=sys.stderr)
        return 2
    try:
        draft = json.loads(inputs[0].read_text(encoding="utf-8"))
        truth = _load_full_match_truth(inputs[1] if len(inputs) > 1 else None)
        inputs = (*inputs, *_consumed_debug_artifacts(args.debug_dir))
        verdicts = _replay_verdicts(args.debug_dir, _NO_VERDICTS_ANCHOR_NOTE)
        replay = replay_anchor_refinement(
            draft,
            _replay_profile(truth),
            truth,
            end_judgements=artifact_end_judgements(verdicts) if verdicts is not None else (),
        )
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the anchor refinement: {exc}", file=sys.stderr)
        return 2
    print(_format_anchor_replay(replay))
    status = _write_json_report(args.draft_out, replay.draft, inputs)
    if status != 0:
        return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _format_anchor_replay(replay: AnchorReplay) -> str:
    lines = [
        "Anchor refinement replay",
        f"  Dropped stoppages: {replay.dropped_stoppages or 'none'}",
        f"  Flagged stoppages: {replay.flagged_stoppages or 'none'}",
        f"  Live-play contradicted stoppages: {replay.contradicted_stoppages or 'none'}",
    ]
    for item in replay.period_starts:
        error = f", error {item.after_error_sec:+.2f}s" if item.after_error_sec is not None else ""
        lines.append(
            f"  P{item.period_number} start: {item.before_sec:.1f}s -> {item.after_sec:.1f}s "
            f"({item.source}){error}"
        )
    before, after = replay.mean_abs_error(after=False), replay.mean_abs_error(after=True)
    if after is not None:
        lines.append(f"  PeriodStart MAE vs first touch: {before:.2f}s -> {after:.2f}s")
    return "\n".join(lines)


def _replay_goal_stoppages_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        return "--tolerance-sec must be a finite non-negative number."
    if not 0.0 <= args.assumed_drop_confidence <= 1.0:
        return "--assumed-drop-confidence must be between 0 and 1."
    inputs = tuple(Path(path).resolve() for path in (args.draft, args.labels) if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    if args.draft_out and args.json_out and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return inputs


def _run_replay_goal_stoppages(args: argparse.Namespace) -> int:
    inputs = _replay_goal_stoppages_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        draft = json.loads(inputs[0].read_text(encoding="utf-8"))
        truth = _load_full_match_truth(inputs[1] if len(inputs) > 1 else None)
        profile = _replay_profile(truth)
        inputs = (*inputs, *_consumed_debug_artifacts(args.debug_dir))
        replay = replay_goal_stoppages(
            draft,
            profile,
            verdicts=_replay_verdicts(args.debug_dir),
            truth=truth,
            tolerance_sec=args.tolerance_sec,
            assumed_drop_confidence=args.assumed_drop_confidence,
            final_score=args.final_score,
        )
        replay.clip_budget, replay.budget_limit_usd = replay_clip_budget(draft, profile)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the goal-stoppage cross-check: {exc}", file=sys.stderr)
        return 2
    print(_format_goal_stoppage_replay(replay))
    status = _write_json_report(args.draft_out, replay.draft, inputs)
    if status != 0:
        return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_duplicates_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    draft_path = Path(args.draft).resolve()
    if not draft_path.is_file():
        return f"input file not found: {draft_path}"
    if args.debug_dir is not None and not Path(args.debug_dir).is_dir():
        return f"debug directory not found: {Path(args.debug_dir).resolve()}"
    if args.json_out is not None and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return (draft_path, *_consumed_debug_artifacts(args.debug_dir))


def _run_replay_duplicates(args: argparse.Namespace) -> int:
    inputs = _replay_duplicates_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        replay = _replay_duplicates(args, inputs[0])
    except (KeyError, TypeError, ValueError, OSError) as exc:
        print(f"Error: cannot replay the duplicate suppression: {exc}", file=sys.stderr)
        return 2
    print("\n".join(replay.render_lines()))
    status = _write_json_report(args.draft_out, replay.draft, inputs)
    if status != 0:
        return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_duplicates(args: argparse.Namespace, draft_path: Path) -> DuplicateReplay:
    """Replay ``--draft`` with the conflict groups and observed goal sides of ``--debug-dir``.

    Raises:
        ValueError: When the draft or the replay bundle cannot be read.
        OSError: When the draft file cannot be opened.
    """
    draft = json.loads(draft_path.read_text(encoding="utf-8"))
    profile = WaterPoloProfile()
    groups: list[list[UUID]] = []
    goal_sides: dict[UUID, str] | None = None
    if args.debug_dir is not None:
        # Imported here: importing the debug package first would close a debug <-> verifier cycle.
        from video_analyzer.debug import load_replay_bundle

        bundle = load_replay_bundle(Path(args.debug_dir))
        groups = artifact_conflict_groups(bundle.merged_candidates, bundle.stages)
        goal_sides = artifact_goal_sides(bundle.merged_candidates, bundle.stages)
    side = args.period1_defended_side
    return replay_duplicates(
        draft,
        profile,
        orientation=hinted_orientation(profile, side) if side else None,
        conflict_groups=groups,
        goal_sides=goal_sides,
    )


def _consumed_debug_artifacts(debug_dir: str | None) -> tuple[Path, ...]:
    """Every file the replay bundle loader reads, protected from ``--draft-out``/``--json-out``.

    The list comes from the loader itself, so it follows symlinked artifact directories exactly
    as the loader does; the same-file check also covers links to each file.
    """
    if debug_dir is None:
        return ()
    # Imported here: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.replay_bundle import replay_bundle_paths

    return tuple(path.resolve() for path in replay_bundle_paths(Path(debug_dir)))


_NO_VERDICTS_GOAL_NOTE: str = "the judgements are rebuilt from the draft."
_NO_VERDICTS_ANCHOR_NOTE: str = "the live-play contradiction is not replayed."


def _replay_verdicts(
    debug_dir: str | None, missing_note: str = _NO_VERDICTS_GOAL_NOTE
) -> VerdictsArtifact | None:
    """The run's verifier verdicts, or ``None`` without a debug directory or verdicts in it.

    ``missing_note`` tells the user what the replay does without verdicts.

    Raises:
        ValueError: When the replay bundle cannot be read (``ReplayBundleError``).
    """
    if debug_dir is None:
        return None
    # Imported here: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug import load_replay_bundle

    verdicts = load_replay_bundle(Path(debug_dir)).verdicts
    if verdicts is None:
        print(
            f"Note: the debug directory has no verifier verdicts; {missing_note}",
            file=sys.stderr,
        )
    return verdicts


def _format_goal_stoppage_replay(replay: GoalStoppageReplay) -> str:
    summary = replay.to_dict()
    assumed = (
        f", assumed drop confidence {replay.assumed_drop_confidence}"
        if replay.assumed_drop_confidence is not None
        else ""
    )
    lines = [
        f"Goal-stoppage cross-check replay (judgements from {replay.source}{assumed})",
        f"  Goals dropped: {summary['dropped']}, flagged for review: {summary['flagged']}",
    ]
    for goal in replay.goals:
        if goal.action == ACTION_KEPT:
            continue
        name = f"{goal.debug_id} " if goal.debug_id else ""
        lines.append(
            f"  {goal.action} {name}goal at {goal.video_time_sec:.1f}s: "
            f"{_goal_causes(goal)}{_truth_suffix(goal.real_goal)}"
        )
    lines.extend(
        f"  removed {anchor.type.value} at {anchor.video_time_sec:.1f}s"
        for anchor in replay.removed_anchors
    )
    lines.extend(f"  {w}" for w in replay.warnings if w.startswith(FINAL_SCORE_MISMATCH_REASON))
    if "groundTruth" in summary:
        scored = summary["groundTruth"]
        lines.append(
            f"  Real goals: {scored['realGoalsBefore']} -> {scored['realGoalsAfter']}; "
            f"false goals: {scored['falseGoalsBefore']} -> {scored['falseGoalsAfter']}"
        )
    if replay.clip_budget is not None:
        lines.append(
            f"  Default settings (not the run's): "
            f"{replay.clip_budget.describe(replay.budget_limit_usd)}"
        )
    return "\n".join(lines)


def _goal_causes(goal: ReplayedGoal) -> str:
    """The rejected anchor of the verifier cross-check, then the reason of every other check."""
    rejected = [f"rejected {goal.rejected_anchor}"] if goal.rejected_anchor else []
    return ", ".join([*rejected, *goal.reasons])


def _truth_suffix(real_goal: bool | None) -> str:
    if real_goal is None:
        return ""
    return " (real goal)" if real_goal else " (false)"


def _replay_goal_links_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    if args.draft is None and args.labels is None:
        return "replay-goal-links needs --draft, --labels or both."
    if args.draft_out is not None and args.draft is None:
        return "--draft-out needs --draft."
    inputs = tuple(Path(path).resolve() for path in (args.draft, args.labels) if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    if args.draft_out and args.json_out and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return inputs


def _run_replay_goal_links(args: argparse.Namespace) -> int:
    inputs = _replay_goal_links_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
        profile = _replay_profile(truth)
        draft_replay = _replay_draft_goal_links(args, profile) if args.draft else None
        truth_replay = replay_truth_goal_links(truth, profile) if truth is not None else None
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the goal links: {exc}", file=sys.stderr)
        return 2
    print(_format_goal_link_replay(draft_replay, truth_replay))
    if draft_replay is not None:
        status = _write_json_report(args.draft_out, draft_replay.draft, inputs)
        if status != 0:
            return status
    summary = {
        "draft": draft_replay.to_dict() if draft_replay is not None else None,
        "groundTruth": truth_replay.to_dict() if truth_replay is not None else None,
    }
    return _write_json_report(args.json_out, summary, inputs)


def _replay_draft_goal_links(
    args: argparse.Namespace, profile: SportProfile
) -> DraftGoalLinkReplay:
    """Relink ``--draft``; ``--debug-dir`` supplies which ``StoppageStart`` anchors were verified.

    Raises:
        ValueError: When the draft or the replay bundle cannot be read (``ReplayBundleError``).
    """
    # Imported here: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug import load_replay_bundle

    draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
    verdicts = None
    if args.debug_dir is not None:
        verdicts = load_replay_bundle(Path(args.debug_dir)).verdicts
        if verdicts is None:
            print(
                "Note: the debug directory has no verifier verdicts; every StoppageStart is "
                "replayed as unverified.",
                file=sys.stderr,
            )
    return replay_draft_goal_links(draft, profile, verdicts)


def _format_goal_link_replay(
    draft_replay: DraftGoalLinkReplay | None, truth_replay: TruthGoalLinkReplay | None
) -> str:
    lines = ["Goal link replay"]
    if draft_replay is not None:
        lines.append(
            f"  Draft isLeadToGoal: {draft_replay.flagged_before} -> {draft_replay.flagged_after} "
            f"(on goals {draft_replay.flagged_on_goals_before} -> "
            f"{draft_replay.flagged_on_goals_after})"
        )
        lines.extend(f"    {link.render()}" for link in draft_replay.links)
    if truth_replay is not None:
        lines.append(f"  Ground truth precision: {truth_replay.precision.render()}")
        lines.append(f"  Ground truth recall:    {truth_replay.recall.render()}")
        lines.extend(f"    {link.render()}" for link in truth_replay.links)
        lines.extend(f"    missed: {name} {sec:.1f}" for sec, name in truth_replay.missed_causes)
    return "\n".join(lines)


def _replay_actor_gates_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    if args.oracle_orientation and not args.labels:
        return "--oracle-orientation needs --labels."
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        return _TOLERANCE_ERROR
    margin = args.min_actor_margin
    if margin is not None and (not math.isfinite(margin) or not 0.0 <= margin <= 1.0):
        return "--min-actor-margin must be between 0 and 1."
    inputs = _pass2_record_inputs(args)
    if isinstance(inputs, str):
        return inputs
    if args.draft_out and args.json_out and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return inputs


def _pass2_record_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """The draft, labels and consumed Pass 2 records, resolved; or an error message."""
    inputs = tuple(Path(path).resolve() for path in (args.draft, args.labels) if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    # The consumed Pass 2 records are inputs too: no output may overwrite them.
    records = sorted(Path(args.debug_dir).resolve().glob(PASS2_RECORD_GLOB))
    return inputs + tuple(path.resolve() for path in records)


def _run_replay_actor_refinement(args: argparse.Namespace) -> int:
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        print("Error: --tolerance-sec must be a non-negative number.", file=sys.stderr)
        return 2
    inputs = _pass2_record_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        draft = json.loads(inputs[0].read_text(encoding="utf-8"))
        report = _actor_refinement_report(args, draft)
        replay = report.after if isinstance(report, BallFilterComparison) else report
        track_score = _actor_track_score(args, draft, replay)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the refined actor matching: {exc}", file=sys.stderr)
        return 2
    print("\n".join(report.render_lines()))
    payload = report.to_dict()
    if track_score is not None:
        print("\n".join(track_score.render_lines()))
        payload["actorTrackScore"] = track_score.to_dict()
    if not replay.complete:
        print(
            f"Warning: {len(replay.incomplete_rows)} event(s) have no usable per-frame evidence "
            "(missing record, pre-#183 record or invalid block); the replay is incomplete.",
            file=sys.stderr,
        )
    guarded = inputs
    if args.actor_labels:
        manifest_path = Path(args.debug_dir) / PASS2_RUN_MANIFEST_NAME
        guarded = (*inputs, Path(args.actor_labels).resolve(), manifest_path.resolve())
    return _write_json_report(args.json_out, payload, guarded)


def _actor_track_score(
    args: argparse.Namespace, draft: dict[str, Any], replay: ActorRefinementReplay
) -> ActorTrackScore | None:
    """Score the picks against ``--actor-labels``; ``ActorTrackLabelError`` is a ``ValueError``."""
    if not args.actor_labels:
        return None
    labels = load_actor_track_labels(Path(args.actor_labels))
    require_matching_run(
        labels,
        draft_job_id=draft.get("jobId"),
        manifest=read_manifest(Path(args.debug_dir)),
    )
    return score_actor_tracks(replay, labels)


def _actor_refinement_report(
    args: argparse.Namespace, draft: dict[str, Any]
) -> ActorRefinementReplay | BallFilterComparison:
    """The plain replay, or the before/after comparison when a ball filter is requested."""
    truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
    records = load_pass2_records(Path(args.debug_dir))
    profile = _replay_profile(truth)
    if args.ball_filter == BALL_FILTER_NONE:
        return replay_actor_refinement(
            draft, records, truth=truth, tolerance_sec=args.tolerance_sec, profile=profile
        )
    return compare_ball_filter(
        draft,
        records,
        mode=args.ball_filter,
        ball_filter=static_ball_filter(profile.ball_filter_spec),
        truth=truth,
        tolerance_sec=args.tolerance_sec,
        profile=profile,
    )


def _run_replay_actor_gates(args: argparse.Namespace) -> int:
    inputs = _replay_actor_gates_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
        replay = _replay_actor_gates(args, draft)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the actor gates: {exc}", file=sys.stderr)
        return 2
    print(_format_actor_gate_replay(replay))
    if not replay.complete:
        print(
            "Warning: the debug directory has no Pass 2 record for "
            f"{len(replay.missing_record_rows)} auto-confirm(s); the replay is incomplete.",
            file=sys.stderr,
        )
    if args.draft_out is not None:
        status = _write_json_report(args.draft_out, gated_draft(draft, replay), inputs)
        if status != 0:
            return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_guardrails_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    if args.oracle_orientation and not args.labels:
        return "--oracle-orientation needs --labels."
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        return _TOLERANCE_ERROR
    confidence = args.min_cap_confidence
    if not math.isfinite(confidence) or not 0.0 <= confidence <= 1.0:
        return "--min-cap-confidence must be between 0 and 1."
    return _pass2_record_inputs(args)


def _run_replay_guardrails(args: argparse.Namespace) -> int:
    inputs = _replay_guardrails_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        replay = _replay_guardrails(args)
    except (KeyError, TypeError, ValueError) as exc:
        print(f"Error: cannot replay the guardrails: {exc}", file=sys.stderr)
        return 2
    print("\n".join(replay.render_lines()))
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_guardrails(args: argparse.Namespace) -> GuardrailReplay:
    truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
    profile = _replay_profile(truth)
    side = (
        oracle_period1_defended_side(truth)
        if args.oracle_orientation and truth is not None
        else args.period1_defended_side
    )
    draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
    return replay_guardrails(
        draft,
        load_pass2_records(Path(args.debug_dir)),
        profile,
        orientation=hinted_orientation(profile, side) if side else None,
        refined=args.refined,
        truth=truth,
        tolerance_sec=args.tolerance_sec,
        min_cap_confidence=args.min_cap_confidence,
        ball_filter=(
            None
            if args.ball_filter == BALL_FILTER_NONE
            else static_ball_filter(profile.ball_filter_spec)
        ),
    )


def _replay_ocr_roster_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths (the snapshot and every Pass 2 record), or an error message."""
    if not math.isfinite(args.min_cap_confidence) or not 0.0 <= args.min_cap_confidence <= 1.0:
        return "--min-cap-confidence must be between 0 and 1."
    debug_dir = Path(args.debug_dir).resolve()
    snapshot = Path(args.snapshot).resolve()
    if not debug_dir.is_dir():
        return f"debug directory not found: {debug_dir}"
    if not snapshot.is_file():
        return f"input file not found: {snapshot}"
    records = sorted(debug_dir.glob(PASS2_RECORD_GLOB))
    return (snapshot, *(path.resolve() for path in records))


def _run_replay_ocr_roster(args: argparse.Namespace) -> int:
    inputs = _replay_ocr_roster_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        replay = _replay_ocr_roster(args)
    except (KeyError, TypeError, ValueError, OSError, SnapshotSourceError) as exc:
        print(f"Error: cannot replay the cap roster: {exc}", file=sys.stderr)
        return 2
    print("\n".join(replay.render_lines()))
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_ocr_roster(args: argparse.Namespace) -> RosterReplay:
    """Replay the OCR readings of ``--debug-dir`` with the lineup and sport of ``--snapshot``."""
    snapshot = load_snapshot_file(Path(args.snapshot))
    return replay_ocr_roster(
        load_pass2_records(Path(args.debug_dir)),
        snapshot.lineup,
        snapshot.event_definitions,
        resolve_sport_profile(snapshot.sport.id),
        min_cap_confidence=args.min_cap_confidence,
    )


def _replay_goalkeepers_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    if not math.isfinite(args.tolerance_sec) or args.tolerance_sec < 0:
        return _TOLERANCE_ERROR
    paths = (args.draft, args.snapshot, args.labels)
    inputs = tuple(Path(path).resolve() for path in paths if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    if args.draft_out and args.json_out and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return inputs


def _run_replay_goalkeepers(args: argparse.Namespace) -> int:
    inputs = _replay_goalkeepers_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        replay = _replay_goalkeepers(args)
    except (KeyError, TypeError, ValueError, SnapshotSourceError) as exc:
        print(f"Error: cannot replay the goalkeeper attribution: {exc}", file=sys.stderr)
        return 2
    print("\n".join(replay.render_lines()))
    if args.draft_out is not None:
        status = _write_json_report(args.draft_out, replay.draft, inputs)
        if status != 0:
            return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_goalkeepers(args: argparse.Namespace) -> GoalkeeperReplay:
    """Replay ``--draft`` with the lineup and sport of ``--snapshot``.

    Raises:
        ValueError: When an input cannot be read or the hint matches no goalkeeper entry.
    """
    snapshot = load_snapshot_file(Path(args.snapshot))
    hints = RuntimeHints(starting_goalkeeper_cap_number=args.starting_gk_cap)
    ensure_starting_goalkeeper_hint(snapshot, hints)
    draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
    truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
    return replay_goalkeepers(
        draft,
        snapshot.lineup,
        resolve_sport_profile(snapshot.sport.id),
        starting_goalkeeper_cap=args.starting_gk_cap,
        truth=truth,
        tolerance_sec=args.tolerance_sec,
    )


def _replay_actor_gates(args: argparse.Namespace, draft: dict) -> ActorGateReplay:
    truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
    profile = _replay_profile(truth)
    side = (
        oracle_period1_defended_side(truth)
        if args.oracle_orientation and truth is not None
        else args.period1_defended_side
    )
    return replay_actor_gates(
        draft,
        load_pass2_records(Path(args.debug_dir)),
        profile,
        orientation=hinted_orientation(profile, side) if side else None,
        min_actor_margin=args.min_actor_margin,
        truth=truth,
        tolerance_sec=args.tolerance_sec,
    )


def _format_actor_gate_replay(replay: ActorGateReplay) -> str:
    margin = "off" if replay.min_actor_margin is None else f"{replay.min_actor_margin}"
    lines = [
        "Actor gate replay",
        f"  Auto-confirms: {len(replay.rows)} -> {len(replay.kept_rows)} "
        f"(LOW_ACTOR_MARGIN {margin}, orientation "
        f"{'resolved' if replay.orientation_resolved else 'unresolved'})",
    ]
    if replay.scored:
        lines.append(
            f"  Precision: {replay.precision_before.render()} -> {replay.precision_after.render()}"
        )
        lost = ", ".join(f"e{row.event_index:02d}" for row in replay.lost_correct) or "none"
        lines.append(f"  Correct auto-confirms lost: {lost}")
    if not replay.complete:
        missing = ", ".join(f"e{row.event_index:02d}" for row in replay.missing_record_rows)
        lines.append(f"  Not evaluated (Pass 2 record missing): {missing}")
    lines.extend(f"    {row.render()}" for row in replay.rows)
    return "\n".join(lines)


def _replay_orientation_inputs(args: argparse.Namespace) -> tuple[Path, ...] | str:
    """Validated input paths, or an error message."""
    needs_labels = args.oracle_orientation or args.oracle_periods
    if needs_labels and not args.labels:
        return "--oracle-orientation and --oracle-periods need --labels."
    if args.periods_count < 1 or not math.isfinite(args.period_minutes) or args.period_minutes <= 0:
        return "--periods-count and --period-minutes must be positive."
    paths = (args.draft, args.labels, args.snapshot)
    inputs = tuple(Path(path).resolve() for path in paths if path)
    missing = next((path for path in inputs if not path.is_file()), None)
    if missing is not None:
        return f"input file not found: {missing}"
    if args.json_out is not None and _same_destination(args.draft_out, args.json_out):
        return _DISTINCT_OUTPUTS_ERROR
    return inputs


def _run_replay_orientation(args: argparse.Namespace) -> int:
    inputs = _replay_orientation_inputs(args)
    if isinstance(inputs, str):
        print(f"Error: {inputs}", file=sys.stderr)
        return 2
    try:
        replay = _replay_orientation(args)
    except (KeyError, TypeError, ValueError, SnapshotSourceError) as exc:
        print(f"Error: cannot replay the match orientation: {exc}", file=sys.stderr)
        return 2
    print(_format_orientation_replay(replay))
    status = _write_json_report(args.draft_out, replay.draft, inputs)
    if status != 0:
        return status
    return _write_json_report(args.json_out, replay.to_dict(), inputs)


def _replay_orientation(args: argparse.Namespace) -> OrientationReplay:
    draft = json.loads(Path(args.draft).resolve().read_text(encoding="utf-8"))
    truth = _load_full_match_truth(Path(args.labels).resolve() if args.labels else None)
    profile = _replay_profile(truth)
    if args.oracle_periods and truth is not None:
        rules = rules_for_replay(profile, args.periods_count, args.period_minutes)
        draft = replay_period_segmentation(draft, rules, oracle_boundary_anchors(truth)).draft
    side = (
        oracle_period1_defended_side(truth)
        if args.oracle_orientation and truth is not None
        else args.period1_defended_side
    )
    catalog = (
        profile.build_event_catalog(load_snapshot_file(Path(args.snapshot)).event_definitions)
        if args.snapshot
        else []
    )
    return replay_orientation(
        draft, profile, hinted_orientation(profile, side), args.periods_count, catalog
    )


def _format_orientation_replay(replay: OrientationReplay) -> str:
    orientation = replay.orientation
    return "\n".join(
        [
            "Match orientation replay",
            f"  Period 1 defends: {orientation.period1_defended_side} "
            f"(source {orientation.source.value}, swap after period "
            f"{orientation.ends_swap_after_period})",
            f"  Relabelled: {replay.relabelled}, dropped: {replay.dropped}, "
            f"flagged unresolved: {replay.flagged}",
            *(f"  - {warning}" for warning in replay.warnings),
        ]
    )


def _same_destination(first: str, second: str) -> bool:
    """True when two output paths name the same file (also through symlinks or hard links)."""
    first_path, second_path = Path(first).resolve(), Path(second).resolve()
    return first_path == second_path or _is_same_file(first_path, (second_path,))


def _load_full_match_truth(labels_path: Path | None) -> FullMatchGroundTruth | None:
    if labels_path is None:
        return None
    labels = parse_labels(labels_path.read_text(encoding="utf-8"))
    if not isinstance(labels, FullMatchGroundTruth):
        raise ValueError("--labels must be a full-match ground truth file.")
    return labels


def _replay_profile(truth: FullMatchGroundTruth | None) -> SportProfile:
    """Sport profile of the labelled match; water polo when the sport is unknown."""
    if truth is None or truth.sport_id is None:
        return WaterPoloProfile()
    try:
        return resolve_sport_profile(truth.sport_id)
    except UnsupportedSnapshotError:
        print(
            f"Note: sport {truth.sport_id} has no profile; replaying with water polo rules.",
            file=sys.stderr,
        )
        return WaterPoloProfile()


def _format_period_replay(replay: PeriodReplay, *, oracle: bool) -> str:
    mode = "oracle boundaries" if oracle else "draft anchors"
    lines = [
        f"Period segmentation replay ({mode})",
        f"  Boundaries: {replay.observed_boundaries} observed, "
        f"{replay.inferred_boundaries} inferred",
        f"  Discarded anchors: {replay.discarded_anchors}",
        f"  Periods with zero active time: {replay.zero_active_periods or 'none'}",
    ]
    for period in replay.periods:
        factor = (
            f"{period.clean_time_factor:.3f}" if period.clean_time_factor is not None else "n/a"
        )
        lines.append(
            f"  P{period.period_number}: {period.start_sec:.1f}s"
            f"{' (inferred)' if period.start_inferred else ''} -> {period.end_sec:.1f}s"
            f"{' (inferred)' if period.end_inferred else ''}, "
            f"active {period.active_sec:.1f}s, K {factor}"
        )
    return "\n".join(lines)


def _input_paths(args: argparse.Namespace) -> tuple[Path, ...]:
    return (Path(args.draft), Path(args.labels))


def _is_same_file(candidate: Path, inputs: tuple[Path, ...]) -> bool:
    """Return True when ``candidate`` is one of ``inputs``, also through symlinks or hard links."""
    if not candidate.exists():
        return False
    return any(path.exists() and candidate.samefile(path) for path in inputs)


def _write_json_report(json_out: str | None, payload: dict, inputs: tuple[Path, ...] = ()) -> int:
    """Write the JSON report; never overwrite an input and never emit NaN or infinity.

    Returns:
        ``0`` on success (or when no destination is given), ``2`` on any destination error.
    """
    if json_out is None:
        return 0
    out_path = Path(json_out)
    try:
        out_path = out_path.resolve()
        if _is_same_file(out_path, inputs):
            print(
                f"Error: --json-out must not overwrite the draft or labels file: {out_path}",
                file=sys.stderr,
            )
            return 2
        text = json.dumps(payload, indent=2, allow_nan=False)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8")
    except (OSError, RuntimeError, ValueError) as exc:
        # RuntimeError: symlink loop while resolving; ValueError: non-finite value in the report.
        print(f"Error: cannot write JSON report to {out_path}: {exc}", file=sys.stderr)
        return 2
    print(f"JSON report written to {out_path}")
    return 0


def _resolve_snapshot(args: argparse.Namespace, settings: Settings) -> MatchSnapshot:
    """Load the snapshot from the local file or the .NET API (mutually exclusive sources)."""
    has_http_args = args.match_id is not None or args.team_id is not None
    if args.snapshot and has_http_args:
        raise SnapshotSourceError("--snapshot cannot be combined with --match-id/--team-id.")
    if args.snapshot:
        snapshot_path = Path(args.snapshot).resolve()
        if not snapshot_path.is_file():
            raise SnapshotSourceError(f"snapshot file not found: {snapshot_path}")
        return load_snapshot_file(snapshot_path)
    if args.match_id is None or args.team_id is None:
        raise SnapshotSourceError(
            "provide either --snapshot <file> or both --match-id and --team-id."
        )
    base_url = args.api_base_url or settings.tta_api_base_url
    if not base_url:
        raise SnapshotSourceError(
            "--api-base-url (or TTA_API_BASE_URL) is required with --match-id/--team-id."
        )
    return fetch_snapshot(
        base_url,
        args.match_id,
        args.team_id,
        timeout_sec=settings.tta_api_timeout_sec,
        api_key=settings.internal_api_key.strip() or None,
        allow_insecure_http=settings.tta_api_allow_insecure_http,
    )


def _build_analyze_request(
    args: argparse.Namespace,
    snapshot: MatchSnapshot,
    video_path: Path,
) -> AnalyzeJobRequest:
    """Build the job request; an empty lineup fails fast here, before any ffmpeg/Gemini work."""
    video_start_utc = (
        datetime.fromisoformat(args.video_start_utc.replace("Z", "+00:00"))
        if args.video_start_utc
        else None
    )
    return AnalyzeJobRequest(
        job_id=uuid4(),
        match_id=snapshot.match.id,
        tracked_team_id=snapshot.teams.tracked.id,
        video_source=VideoSource(kind="local_path", local_path=str(video_path)),
        video_start_utc=video_start_utc,
        match_snapshot=snapshot,
        runtime_hints=RuntimeHints(
            tracked_cap_color_hint=args.tracked_cap_color,
            opponent_cap_color_hint=args.opponent_cap_color,
            period1_defended_side=args.period1_defended_side,
            starting_goalkeeper_cap_number=args.starting_gk_cap,
            pool_roi=args.pool_roi,
            final_score=args.final_score,
        ),
        analysis_options=AnalysisOptions(
            generate_player_presences=args.generate_presences,
            skip_pass2=args.skip_pass2,
        ),
    )


def _run_analyze(args: argparse.Namespace, settings: Settings) -> int:
    video_path = Path(args.video).resolve()
    out_path = Path(args.out).resolve()
    debug_dir = Path(args.debug_dir).resolve() if args.debug_dir else None

    if not video_path.is_file():
        print(f"Error: video file not found: {video_path}", file=sys.stderr)
        return 2

    try:
        snapshot = _resolve_snapshot(args, settings)
        request = _build_analyze_request(args, snapshot, video_path)
    except SnapshotSourceError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except (ValidationError, ValueError) as exc:
        print(f"Error: invalid analysis request: {_first_error_message(exc)}", file=sys.stderr)
        return 2

    def on_progress(stage: str, pct: int) -> None:
        print(f"[{pct:3d}%] {stage}")

    orchestrator = build_default_orchestrator(settings)
    draft = orchestrator.run(
        request=request,
        progress_callback=on_progress,
        debug_dir=debug_dir,
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(draft.model_dump(mode="json", by_alias=True), indent=2),
        encoding="utf-8",
    )

    print(
        f"Draft saved to {out_path} "
        f"(events={len(draft.events)}, anchors={len(draft.time_anchors)}, "
        f"resolved={draft.diagnostics.resolved_actor_count}, "
        f"unresolved={draft.diagnostics.unresolved_actor_count})."
    )
    usage_summary = _format_gemini_usage_summary(draft.diagnostics.gemini_usage)
    if usage_summary is not None:
        print(usage_summary)
    return 0


def _first_error_message(exc: ValueError) -> str:
    """Return a concise, stack-trace-free message from a validation or value error."""
    if isinstance(exc, ValidationError):
        return "; ".join(str(error["msg"]).removeprefix("Value error, ") for error in exc.errors())
    return str(exc)


def _format_gemini_usage_summary(gemini_usage: GeminiUsageDiagnostics) -> str | None:
    """Format a concise one-line CLI summary of Gemini token usage and estimated USD cost."""
    total = gemini_usage.total
    if total.call_count <= 0:
        return None
    cost = gemini_usage.estimated_cost
    if cost is not None and cost.total_cost_usd is not None:
        cost_text = f"~${cost.total_cost_usd:.6f} USD"
    elif cost is not None and not cost.pricing_configured:
        cost_text = "unconfigured"
    else:
        cost_text = "unavailable"
    prompt_text = str(total.prompt_tokens) if total.prompt_tokens is not None else "n/a"
    output_text = str(total.candidates_tokens) if total.candidates_tokens is not None else "n/a"
    thoughts_text = str(total.thoughts_tokens) if total.thoughts_tokens is not None else "n/a"
    total_text = str(total.total_tokens) if total.total_tokens is not None else "n/a"
    return (
        f"Gemini usage: calls={total.call_count}, "
        f"prompt={prompt_text}, output={output_text}, "
        f"thoughts={thoughts_text}, total={total_text} tokens, "
        f"est_cost={cost_text}."
    )


_STUDIO_COMMANDS: dict[str, Callable[[argparse.Namespace, Settings], int]] = {
    PARSE_PROTOCOL_COMMAND: run_parse_protocol,
    STUDIO_STITCH_COMMAND: run_studio_stitch,
    STUDIO_CROP_COMMAND: run_studio_crop,
}

_OFFLINE_COMMANDS: dict[str, Callable[[argparse.Namespace], int]] = {
    "evaluate": _run_evaluate,
    "replay-periods": _run_replay_periods,
    "replay-anchors": _run_replay_anchors,
    "replay-orientation": _run_replay_orientation,
    "replay-goal-links": _run_replay_goal_links,
    "replay-actor-gates": _run_replay_actor_gates,
    "replay-guardrails": _run_replay_guardrails,
    "replay-actor-refinement": _run_replay_actor_refinement,
    "replay-goalkeepers": _run_replay_goalkeepers,
    "replay-goal-stoppages": _run_replay_goal_stoppages,
    "replay-duplicates": _run_replay_duplicates,
    "replay-ocr-roster": _run_replay_ocr_roster,
    REPLAY_GOAL_CAUSES_COMMAND: run_replay_goal_causes,
    "render-frame-evidence": run_render_frame_evidence,
}
"""Commands that run fully offline, without settings, API keys or an ``.env`` file."""


if __name__ == "__main__":
    raise SystemExit(main())
