"""``studio-stitch`` and ``studio-crop`` CLI (#277): Match Studio media without a server."""

from __future__ import annotations

import argparse
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import Any, get_args
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.cli_support import (
    FAILURE_EXIT_CODE,
    USAGE_ERROR_EXIT_CODE,
    add_env_file_argument,
    add_studio_snapshot_arguments,
    fail,
    is_same_file,
    load_studio_snapshot,
    print_lines,
)
from video_analyzer.config import Settings
from video_analyzer.media.ffmpeg_client import FFmpegClient
from video_analyzer.snapshot_source import SnapshotSourceError
from video_analyzer.studio.errors import (
    StudioCropError,
    StudioError,
    StudioProjectBusyError,
    StudioProjectNotFoundError,
    StudioReviewNotReadyError,
)
from video_analyzer.studio.job_manager import StudioJobManager
from video_analyzer.studio.loupe import (
    CropImageFormat,
    NativeCrop,
    StudioCropRequest,
    StudioLoupe,
)
from video_analyzer.studio.project_models import (
    StudioJobState,
    StudioPeriodClip,
    StudioProject,
    StudioProjectCreateRequest,
    StudioProjectPatchRequest,
    StudioSegmentEntry,
    StudioSegmentMap,
)
from video_analyzer.studio.project_store import StudioProjectStore
from video_analyzer.studio.protocol_models import ProtocolParseResponse
from video_analyzer.studio.stitch_manager import StudioStitchManager
from video_analyzer.studio.stitcher import StudioStitcher

STUDIO_STITCH_COMMAND: str = "studio-stitch"
STUDIO_CROP_COMMAND: str = "studio-crop"

_POLL_INTERVAL_SEC = 0.5
_BOX_VALUES = 4
_SECONDS_PER_MINUTE = 60
_MILLISECONDS_PER_SECOND = 1000
_PNG_SUFFIX = ".png"
# The remaining fields of a crop request are the four values of --box.
_OPTION_BY_CROP_FIELD = {
    "video_time_sec": "--time-sec",
    "max_output_size": "--max-output-size",
    "quality": "--quality",
}


def add_studio_parsers(subparsers: argparse._SubParsersAction) -> None:
    """Register ``studio-stitch`` and ``studio-crop``."""
    _add_stitch_parser(subparsers)
    _add_crop_parser(subparsers)


def _add_stitch_parser(subparsers: argparse._SubParsersAction) -> None:
    cmd = subparsers.add_parser(
        STUDIO_STITCH_COMMAND,
        help=(
            "Create or update a Match Studio project and stitch its period clips into one 1080p "
            "review video (local FFmpeg, no API calls)."
        ),
    )
    add_studio_snapshot_arguments(cmd, required=False)
    cmd.add_argument(
        "--clip",
        action="append",
        type=_parse_clip,
        default=[],
        metavar="PERIOD=PATH",
        help="Source clip of a period; repeat it in playing order, also for a period in parts.",
    )
    cmd.add_argument(
        "--project-id",
        type=UUID,
        default=None,
        help="Project to update, or the id of the new project (default: a random id).",
    )
    cmd.add_argument(
        "--protocol-json",
        default=None,
        help="Optional parse-protocol --json-out file to store in the project.",
    )
    add_projects_dir_argument(cmd)
    add_env_file_argument(cmd)


def _add_crop_parser(subparsers: argparse._SubParsersAction) -> None:
    cmd = subparsers.add_parser(
        STUDIO_CROP_COMMAND,
        help=(
            "Save a native-resolution crop of the source clip behind a moment of the review "
            "video (local FFmpeg, no API calls)."
        ),
    )
    cmd.add_argument("--project-id", type=UUID, required=True, help="A stitched project.")
    cmd.add_argument(
        "--time-sec", type=float, required=True, help="Time in the stitched review video."
    )
    cmd.add_argument(
        "--box",
        type=_parse_box,
        default=(0.0, 0.0, 1.0, 1.0),
        metavar="X,Y,W,H",
        help="Region as fractions of the review frame (default: 0,0,1,1).",
    )
    cmd.add_argument(
        "--max-output-size",
        type=int,
        default=None,
        help="Longest side of the image, 64-2048 (default: 1024); only larger crops are scaled.",
    )
    cmd.add_argument(
        "--format",
        choices=get_args(CropImageFormat),
        default=None,
        help="Image format (default: png for a .png file, else jpeg).",
    )
    cmd.add_argument(
        "--quality", type=int, default=None, help="JPEG quality, 50-100 (default: 92)."
    )
    cmd.add_argument("--out", required=True, help="Destination image file.")
    add_projects_dir_argument(cmd)
    add_env_file_argument(cmd)


def add_projects_dir_argument(cmd: argparse.ArgumentParser) -> None:
    """Add ``--projects-dir``."""
    cmd.add_argument(
        "--projects-dir",
        default=None,
        help="Folder of the Studio projects (default: STUDIO_PROJECTS_DIR setting).",
    )


def _parse_clip(text: str) -> tuple[int, str]:
    """Parse ``PERIOD=PATH``; the stored path is absolute, so it works from any folder."""
    period, _, path = text.partition("=")
    if not (period.isascii() and period.isdigit() and int(period) > 0 and path.strip()):
        raise argparse.ArgumentTypeError(f"expected PERIOD=PATH, e.g. 1=clip.MOV, got '{text}'.")
    return int(period), str(Path(path).resolve())


def _parse_box(text: str) -> tuple[float, ...]:
    """Parse ``X,Y,W,H``; the range checks belong to :class:`StudioCropRequest`."""
    try:
        values = tuple(float(part) for part in text.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"expected four numbers X,Y,W,H, got '{text}'.") from exc
    if len(values) != _BOX_VALUES:
        raise argparse.ArgumentTypeError(f"expected four numbers X,Y,W,H, got '{text}'.")
    return values


def open_project_store(args: argparse.Namespace, settings: Settings) -> StudioProjectStore:
    """Open the projects folder of ``--projects-dir`` or of the settings.

    A running service may own jobs in this folder, so none of them is marked as interrupted.
    """
    folder = Path(args.projects_dir) if args.projects_dir else settings.resolved_studio_projects_dir
    return StudioProjectStore(folder, recover_interrupted=False)


# --------------------------------------------------------------------- studio-stitch


def run_studio_stitch(args: argparse.Namespace, settings: Settings) -> int:
    """Run ``studio-stitch``.

    Args:
        args: Parsed arguments.
        settings: Service settings (FFmpeg, projects folder and .NET API access).

    Returns:
        ``0`` when the review video was made, ``1`` when stitching failed or was cancelled, ``2``
        on unusable input.
    """
    store = open_project_store(args, settings)
    manager = StudioStitchManager(store, StudioStitcher(FFmpegClient.from_settings(settings)))
    try:
        project_id = _save_project(args, settings, store).project_id
        manager.start(project_id)
        project = follow_job(store, manager, project_id)
    except ValidationError as exc:
        return fail(f"invalid project: {exc.errors()[0]['msg']}", USAGE_ERROR_EXIT_CODE)
    except (SnapshotSourceError, StudioError, OSError) as exc:
        return fail(str(exc), USAGE_ERROR_EXIT_CODE)
    finally:
        manager.shutdown()
    state = project.stitch_state
    failure = explain_failure(state, "stitch")
    if failure is not None:
        return fail(failure, FAILURE_EXIT_CODE)
    assert state.segment_map is not None
    print_lines(
        [
            f"projectId: {project_id}",
            f"reviewVideoPath: {store.review_video(project)}",
            *format_segment_map(state.segment_map),
        ]
    )
    return 0


def _save_project(
    args: argparse.Namespace, settings: Settings, store: StudioProjectStore
) -> StudioProject:
    """Update the project of ``--project-id`` with the given arguments, or create a new one."""
    changes: dict[str, Any] = {}
    if args.clip:
        changes["period_clips"] = _build_clips(args.clip)
    if args.protocol_json is not None:
        changes["protocol"] = _load_protocol(Path(args.protocol_json))
    if args.snapshot is not None or args.match_id is not None:
        changes["studio_snapshot"] = load_studio_snapshot(args, settings)
    if args.project_id is not None and _exists(store, args.project_id):
        store.recover_interrupted_stitch(args.project_id)
        return store.patch(args.project_id, StudioProjectPatchRequest(**changes))
    if "studio_snapshot" not in changes:
        raise SnapshotSourceError("--snapshot or --match-id is required for a new project.")
    return store.create(StudioProjectCreateRequest(**changes), args.project_id)


def _exists(store: StudioProjectStore, project_id: UUID) -> bool:
    try:
        store.get(project_id)
    except StudioProjectNotFoundError:
        return False
    return True


def _build_clips(clips: Sequence[tuple[int, str]]) -> list[StudioPeriodClip]:
    """Number the clips of each period in the order of the arguments."""
    parts: Counter[int] = Counter()
    built: list[StudioPeriodClip] = []
    for period, path in clips:
        built.append(
            StudioPeriodClip(period_number=period, order_in_period=parts[period], local_path=path)
        )
        parts[period] += 1
    return built


def _load_protocol(path: Path) -> ProtocolParseResponse:
    try:
        return ProtocolParseResponse.model_validate_json(path.resolve().read_bytes())
    except ValidationError as exc:
        raise StudioError(f"--protocol-json is not a parse-protocol result: {path}") from exc


def follow_job(
    store: StudioProjectStore, manager: StudioJobManager, project_id: UUID
) -> StudioProject:
    """Print every new stage until a background job has ended; Ctrl+C cancels it.

    Returns:
        The project with the final state of the job.
    """
    try:
        return _print_stages(store, manager, project_id)
    except KeyboardInterrupt:
        print_lines(["Cancelling..."])
        # The job may still wait for the answer of a model, which nothing can interrupt.
        with suppress(StudioProjectBusyError):
            manager.cancel(project_id)
        return _print_stages(store, manager, project_id)


def explain_failure(state: StudioJobState, name: str) -> str | None:
    """Tell why a job that has ended has no result; ``None`` if it was completed."""
    if state.is_active:
        return f"the {name} has stopped, but that could not be saved."
    return None if state.status == "completed" else state.error_message or f"{name} {state.status}."


def _print_stages(
    store: StudioProjectStore, manager: StudioJobManager, project_id: UUID
) -> StudioProject:
    printed: str | None = None
    while True:
        # Asked first, so that the project read afterwards is the final one.
        is_running = manager.is_running(project_id)
        project = store.get(project_id)
        state = manager.state_of(project)
        if state.stage != printed:
            printed = state.stage
            print_lines([f"[{state.progress_percent:3d}%] {state.stage}"])
        if not is_running:
            return project
        time.sleep(_POLL_INTERVAL_SEC)


def format_segment_map(segment_map: StudioSegmentMap) -> list[str]:
    """Format the review format and one table row per segment."""
    return [
        f"Review video: {segment_map.review_width}x{segment_map.review_height}, "
        f"{segment_map.review_fps:g} fps, {_format_time(segment_map.total_duration_sec)}",
        "Segment map:",
        "  #  period  part  start         end           content box              source",
        *(_format_segment(segment) for segment in segment_map.segments),
    ]


def _format_segment(segment: StudioSegmentEntry) -> str:
    box = ",".join(f"{value:.3f}" for value in segment.content_box_normalized)
    return (
        f"  {segment.segment_index:<2} {segment.period_number:<7} {segment.order_in_period + 1:<5} "
        f"{_format_time(segment.stitched_start_sec):<13} "
        f"{_format_time(segment.stitched_end_sec):<13} {box:<24} {segment.source_path}"
    )


def _format_time(seconds: float) -> str:
    """Format seconds as ``m:ss.mmm``."""
    minutes, rest = divmod(round(seconds, 3), _SECONDS_PER_MINUTE)
    return f"{int(minutes)}:{rest:06.3f}"


# --------------------------------------------------------------------- studio-crop


def run_studio_crop(args: argparse.Namespace, settings: Settings) -> int:
    """Run ``studio-crop``.

    Args:
        args: Parsed arguments.
        settings: Service settings (FFmpeg and projects folder).

    Returns:
        ``0`` when the image was written, ``1`` when the frame could not be decoded, ``2`` on
        unusable input or an unwritable ``--out``.
    """
    store = open_project_store(args, settings)
    loupe = StudioLoupe(FFmpegClient.from_settings(settings))
    try:
        request = _build_crop_request(args)
        project = store.get(args.project_id)
        segment_map = _stitched_segment_map(project)
        destination = _prepare_destination(args.out, store, project, segment_map)
        started = time.perf_counter()
        crop = loupe.crop(segment_map, request)
        elapsed_ms = (time.perf_counter() - started) * _MILLISECONDS_PER_SECOND
        destination.write_bytes(crop.image)
    except ValidationError as exc:
        error = exc.errors()[0]
        option = _OPTION_BY_CROP_FIELD.get(str(error["loc"][0]), "--box")
        return fail(f"invalid {option}: {error['msg']}", USAGE_ERROR_EXIT_CODE)
    except StudioCropError as exc:
        return fail(str(exc), FAILURE_EXIT_CODE)
    except (StudioError, OSError) as exc:
        return fail(str(exc), USAGE_ERROR_EXIT_CODE)
    print_lines([*format_crop(crop, elapsed_ms), f"Written to: {destination}"])
    return 0


def _build_crop_request(args: argparse.Namespace) -> StudioCropRequest:
    """Validate the arguments; omitted ones keep the defaults of the API."""
    x, y, w, h = args.box
    is_png = Path(args.out).suffix.lower() == _PNG_SUFFIX
    optional = {"max_output_size": args.max_output_size, "quality": args.quality}
    return StudioCropRequest(
        video_time_sec=args.time_sec,
        x=x,
        y=y,
        w=w,
        h=h,
        format=args.format or ("png" if is_png else "jpeg"),
        **{name: value for name, value in optional.items() if value is not None},
    )


def _stitched_segment_map(project: StudioProject) -> StudioSegmentMap:
    segment_map = project.stitch_state.segment_map
    if segment_map is None:
        raise StudioReviewNotReadyError(
            f"project '{project.project_id}' has no review video; "
            f"run {STUDIO_STITCH_COMMAND} first."
        )
    return segment_map


def _prepare_destination(
    out: str, store: StudioProjectStore, project: StudioProject, segment_map: StudioSegmentMap
) -> Path:
    """Resolve ``--out``, which must never overwrite the original footage or the project.

    Raises:
        OSError: The folder cannot be created, or the destination is one of the project's videos.
    """
    destination = Path(out).resolve()
    if destination.is_dir():
        raise IsADirectoryError(f"--out is a directory: {destination}")
    # The clips may have changed since the last stitch.
    sources = {segment.source_path for segment in segment_map.segments}
    sources |= {clip.local_path for clip in project.period_clips}
    if any(is_same_file(destination, source) for source in sources):
        raise FileExistsError(f"--out must not overwrite a source clip: {destination}")
    if destination.is_relative_to(store.project_dir(project.project_id)):
        raise FileExistsError(f"--out must not be inside the project folder: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination


def format_crop(crop: NativeCrop, elapsed_ms: float) -> list[str]:
    """Format where a native crop was taken from and how long it took."""
    x, y, width, height = crop.crop_rect
    return [
        f"Source: {crop.source_path} (period {crop.period_number})",
        f"Offset: {crop.source_offset_sec:.3f} s",
        f"Native rect: x={x}, y={y}, {width}x{height} px",
        f"Image: {crop.width}x{crop.height} px, {crop.media_type}, {len(crop.image)} bytes",
        f"Elapsed: {elapsed_ms:.0f} ms",
    ]
