"""``studio-analyze`` and ``studio-reattribute`` CLI (#279): the Match Studio draft of a project."""

from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from pydantic_core import from_json

from video_analyzer.cli_protocol import format_unplaced_hints
from video_analyzer.cli_studio import (
    add_projects_dir_argument,
    explain_failure,
    follow_job,
    open_project_store,
)
from video_analyzer.cli_support import (
    FAILURE_EXIT_CODE,
    USAGE_ERROR_EXIT_CODE,
    add_env_file_argument,
    add_json_out_argument,
    fail,
    format_gemini_usage_summary,
    prepare_json_out,
    print_lines,
    write_json,
)
from video_analyzer.config import Settings
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.pass1.models import GoalSide
from video_analyzer.schemas.draft import DraftPlayerPresence
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.draft_models import (
    StudioAnalysisDraft,
    StudioAnalyzeRequest,
    StudioReattributeRequest,
)
from video_analyzer.studio.errors import StudioError
from video_analyzer.studio.project_models import StudioExecutionMode
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.protocol_models import CAP_COLORS, GUEST, HOME
from video_analyzer.studio.services import build_analysis_manager

STUDIO_ANALYZE_COMMAND: str = "studio-analyze"
STUDIO_REATTRIBUTE_COMMAND: str = "studio-reattribute"

_INTERACTIVE: StudioExecutionMode = "interactive"
_PRESENCES_KEY = "presences"
_PRESENCES = TypeAdapter(list[DraftPlayerPresence])
_DRAFT_LABEL = "draft"


def add_studio_analysis_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``studio-analyze`` and ``studio-reattribute``."""
    _add_analyze_parser(subparsers)
    _add_reattribute_parser(subparsers)


def _add_analyze_parser(subparsers: argparse._SubParsersAction) -> None:
    cmd = subparsers.add_parser(
        STUDIO_ANALYZE_COMMAND,
        help=(
            "Analyze the stitched review video of a Match Studio project for both teams (paid "
            "Gemini requests) and align it with the protocol of the project."
        ),
    )
    cmd.add_argument("--project-id", type=UUID, required=True, help="A stitched project.")
    cmd.add_argument(
        "--skip-pass2",
        action="store_true",
        help="Do not track the players and do not read their caps.",
    )
    cmd.add_argument(
        "--home-cap-color",
        choices=CAP_COLORS,
        default=None,
        help="Cap color of the home team; only used without a protocol (default: white).",
    )
    cmd.add_argument(
        "--period1-home-defended-side",
        choices=get_args(GoalSide),
        default=None,
        help="Goal that the home team defends in period 1, as seen in the video.",
    )
    cmd.add_argument(
        "--execution-mode",
        choices=get_args(StudioExecutionMode),
        default=_INTERACTIVE,
        help=(
            "'batch' sends all Gemini requests as batch jobs for half the price, but waiting for "
            "them can take hours. Started again, the command goes on with the same jobs; Ctrl+C "
            "cancels them (default: interactive)."
        ),
    )
    _add_output_arguments(cmd)


def _add_reattribute_parser(subparsers: argparse._SubParsersAction) -> None:
    cmd = subparsers.add_parser(
        STUDIO_REATTRIBUTE_COMMAND,
        help=(
            "Attribute the events of a draft again with the current presences, goalkeepers and "
            "captains (no video, no API calls unless crops are rescanned)."
        ),
    )
    cmd.add_argument("--project-id", type=UUID, required=True, help="An analyzed project.")
    cmd.add_argument(
        "--presences-json",
        default=None,
        help=(
            "Presences to store in the project first: a JSON array, or an object with a "
            "'presences' array such as a saved project."
        ),
    )
    cmd.add_argument(
        "--rescan-unresolved-crops",
        action="store_true",
        help="Read the saved crop sheets of open events again (paid Gemini requests).",
    )
    _add_output_arguments(cmd)


def _add_output_arguments(cmd: argparse.ArgumentParser) -> None:
    add_json_out_argument(cmd, "draft JSON")
    add_projects_dir_argument(cmd)
    add_env_file_argument(cmd)


# --------------------------------------------------------------------- studio-analyze


def run_studio_analyze(args: argparse.Namespace, settings: Settings) -> int:
    """Run ``studio-analyze``.

    Args:
        args: Parsed arguments.
        settings: Service settings (FFmpeg, Gemini, detector and projects folder).

    Returns:
        ``0`` when the draft was made, ``1`` when the analysis failed or was cancelled, ``2`` on
        unusable input or an unwritable ``--json-out``.
    """
    store = open_project_store(args, settings)
    analyses = StudioAnalysisStore(store)
    manager = build_analysis_manager(settings, FFmpegClient.from_settings(settings), analyses)
    request = StudioAnalyzeRequest(
        skip_pass2=args.skip_pass2,
        home_cap_color_hint=args.home_cap_color,
        period1_home_defended_side=args.period1_home_defended_side,
        execution_mode=args.execution_mode,
    )
    try:
        json_out = _json_destination(args, store)
        # Batch jobs stay known, and the new analysis takes over those that fit it.
        store.recover_interrupted_analysis(args.project_id, keep_batch=False)
        manager.start(args.project_id, request)
        project = follow_job(store, manager, args.project_id)
    except (StudioError, OSError) as exc:
        return fail(str(exc), USAGE_ERROR_EXIT_CODE)
    finally:
        manager.shutdown()
    failure = explain_failure(project.analysis_state, "analysis")
    if failure is not None:
        return fail(failure, FAILURE_EXIT_CODE)
    return _report(analyses.draft(args.project_id), json_out)


# --------------------------------------------------------------------- studio-reattribute


def run_studio_reattribute(args: argparse.Namespace, settings: Settings) -> int:
    """Run ``studio-reattribute``.

    Args:
        args: Parsed arguments.
        settings: Service settings (projects folder, and Gemini for a rescan).

    Returns:
        ``0`` when the draft was updated, ``2`` on unusable input or an unwritable
        ``--json-out``. Crop sheets that cannot be read again are listed as warnings.
    """
    store = open_project_store(args, settings)
    manager = build_analysis_manager(
        settings, FFmpegClient.from_settings(settings), StudioAnalysisStore(store)
    )
    try:
        json_out = _json_destination(args, store)
        changes: dict[str, Any] = {}
        if args.presences_json is not None:
            changes["presences"] = _load_presences(Path(args.presences_json))
        request = StudioReattributeRequest(
            rescan_unresolved_crops=args.rescan_unresolved_crops, **changes
        )
        draft = manager.reattribute(args.project_id, request)
    except (StudioError, OSError) as exc:
        return fail(str(exc), USAGE_ERROR_EXIT_CODE)
    finally:
        manager.shutdown()
    return _report(draft, json_out)


def _load_presences(path: Path) -> list[DraftPlayerPresence]:
    """Read ``--presences-json``.

    Raises:
        OSError: The file cannot be read.
        StudioError: The file has no presences.
    """
    data = path.resolve().read_bytes()
    try:
        document = from_json(data)
        if isinstance(document, dict):
            document = document.get(_PRESENCES_KEY)
        return _PRESENCES.validate_python(document)
    except ValidationError as exc:
        error = exc.errors()[0]
        place = ".".join(str(part) for part in error["loc"]) or _PRESENCES_KEY
        raise StudioError(f"--presences-json is not usable: {place}: {error['msg']}") from exc
    except ValueError as exc:
        raise StudioError(f"--presences-json is not a JSON file: {path}") from exc


# --------------------------------------------------------------------- output


def _json_destination(args: argparse.Namespace, store: StudioProjectStore) -> Path | None:
    """Resolve ``--json-out``, which must never overwrite the footage or the project.

    Raises:
        OSError: The destination is not usable.
        StudioError: The project cannot be read, or the destination is in its folder.
    """
    project = store.get(args.project_id)
    folder = store.project_dir(args.project_id)
    if args.json_out is not None and Path(args.json_out).resolve().is_relative_to(folder):
        raise StudioError(f"--json-out must not be inside the project folder: {folder}")
    return prepare_json_out(args, (*project.source_paths, getattr(args, "presences_json", None)))


def _report(draft: StudioAnalysisDraft, json_out: Path | None) -> int:
    exit_code = write_json(json_out, draft, _DRAFT_LABEL)
    print_lines(format_draft_summary(draft))
    return exit_code


def format_draft_summary(draft: StudioAnalysisDraft) -> list[str]:
    """Format what a reviewer wants to know first about a draft."""
    events, counts = draft.events, draft.diagnostics
    sides = Counter(event.team_side for event in events)
    flagged = sum(event.needs_review for event in events)
    warnings = [*counts.warnings, *counts.attribution_warnings]
    substitutions = draft.off_camera_substitution_warnings
    usage = format_gemini_usage_summary(counts.gemini_usage)
    return [
        f"projectId: {draft.project_id}",
        f"draftId: {draft.draft_id} (revision {draft.revision})",
        f"Events: {len(events)} (home {sides[HOME]}, guest {sides[GUEST]}), {flagged} to review",
        f"Players: {counts.resolved_actor_count} found, {counts.unresolved_actor_count} open",
        f"Protocol events: {counts.protocol_matched_count} seen in the video, "
        f"{counts.protocol_interpolated_count} with an estimated time, "
        f"{counts.protocol_outside_coverage_count} outside the video",
        f"Dropped, not in the protocol: goals {counts.protocol_dropped_false_goals}, "
        f"other events {counts.protocol_dropped_visual_events}, "
        f"goal stoppages {counts.pruned_goal_stoppages}",
        f"Off-camera substitutions: {len(substitutions) or 'none'}",
        *(f"  {substitution.message}" for substitution in substitutions),
        *format_unplaced_hints(draft.unplaced_roster_hints),
        f"Warnings: {len(warnings) or 'none'}",
        *(f"  {warning}" for warning in warnings),
        *([usage] if usage else []),
    ]
