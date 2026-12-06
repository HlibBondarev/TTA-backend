"""``replay-goal-causes``: score a run's goal back-tracking answers offline (#213)."""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

from video_analyzer.eval.goal_cause_replay import (
    DEFAULT_GOAL_CAUSE_TOLERANCE_SEC,
    load_full_match_truth,
    load_goal_causes,
    replay_goal_causes,
)

REPLAY_GOAL_CAUSES_COMMAND: str = "replay-goal-causes"
INPUT_ERROR_EXIT_CODE: int = 2


def add_replay_goal_causes_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``replay-goal-causes`` command."""
    replay_cmd = subparsers.add_parser(
        REPLAY_GOAL_CAUSES_COMMAND,
        help=(
            "Score a run's verifier/goal_causes.json against the full-match ground truth: "
            "created-cause precision, isLeadToGoal and Assist recall and actor-box coverage "
            "(fully offline, no API calls)."
        ),
    )
    replay_cmd.add_argument(
        "--debug-dir",
        required=True,
        help="The run's --debug-dir; its verifier/goal_causes.json is scored.",
    )
    replay_cmd.add_argument("--labels", required=True, help="Full-match ground truth JSON file.")
    replay_cmd.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_GOAL_CAUSE_TOLERANCE_SEC,
        help=(
            "Largest distance in seconds between a cause and its ground-truth label "
            f"(default {DEFAULT_GOAL_CAUSE_TOLERANCE_SEC:g})."
        ),
    )
    replay_cmd.add_argument(
        "--json", action="store_true", help="Print the report as JSON instead of text."
    )


def run_replay_goal_causes(args: argparse.Namespace) -> int:
    """Print the goal back-tracking scores; exit code 2 on unreadable or invalid input."""
    if not math.isfinite(args.tolerance) or args.tolerance < 0:
        print("Error: --tolerance must be a finite, non-negative number.", file=sys.stderr)
        return INPUT_ERROR_EXIT_CODE
    try:
        artifact = load_goal_causes(Path(args.debug_dir))
        truth = load_full_match_truth(Path(args.labels))
    except (OSError, ValueError) as exc:
        print(f"Error: cannot replay the goal back-tracking answers: {exc}", file=sys.stderr)
        return INPUT_ERROR_EXIT_CODE
    replay = replay_goal_causes(artifact, truth, args.tolerance)
    if args.json:
        print(json.dumps(replay.to_dict(), indent=2))
    else:
        print("\n".join(replay.render_lines()))
    return 0
