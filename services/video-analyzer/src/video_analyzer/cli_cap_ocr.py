"""``benchmark-cap-ocr`` CLI (#209): offline cap-OCR benchmark over saved crop sheets."""

from __future__ import annotations

import argparse
import logging
import math
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from video_analyzer.config import Settings, parse_gemini_model_pricing
from video_analyzer.eval.cap_ocr_benchmark import (
    BenchmarkConfigError,
    BenchmarkInputs,
    CapOcrBenchmark,
    GeminiAccess,
    write_report,
)
from video_analyzer.eval.cap_ocr_budget import DEFAULT_MAX_COST_USD
from video_analyzer.eval.cap_ocr_labels import (
    CropLabel,
    CropLabelError,
    init_labels,
    list_sheet_names,
    list_unlabelled,
    load_crop_labels,
)
from video_analyzer.eval.cap_ocr_variants import (
    RECORDED_NAME,
    BenchmarkVariant,
    UnknownVariantError,
    format_variant_list,
    resolve_variants,
)
from video_analyzer.snapshot_source import SnapshotSourceError, load_snapshot_file

SettingsLoader = Callable[[str | None], Settings | None]

COMMAND_NAME = "benchmark-cap-ocr"
_USAGE_ERROR = 2
_ENV_FILE_HELP = "Path to .env configuration file (default: .env in current directory if present)."


def _non_negative_float(text: str) -> float:
    try:
        value = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a number.") from exc
    if not math.isfinite(value) or value < 0.0:
        raise argparse.ArgumentTypeError("must be a finite number >= 0.")
    return value


def add_cap_ocr_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register ``benchmark-cap-ocr``."""
    cmd = subparsers.add_parser(
        COMMAND_NAME,
        help=(
            "Benchmark cap OCR variants (model, prompt strictness, crop filter, thinking) on the "
            "saved event_NNN_crops.jpg sheets of a Pass 2 debug directory, scored against "
            "hand-labelled visible caps. Gemini variants are paid and limited by an estimated "
            "--max-cost; the recorded variant, --list-variants, --list-unlabelled and "
            "--init-labels are free."
        ),
    )
    cmd.add_argument(
        "--debug-dir",
        default=None,
        help="Pass 2 debug directory holding event_NNN_crops.jpg and event_NNN_pass2.json.",
    )
    cmd.add_argument(
        "--crop-labels",
        default=None,
        help="Local crop-label JSON (visibleCap / capColor per sheet); required except with "
        "--list-variants.",
    )
    cmd.add_argument(
        "--variant",
        action="append",
        default=None,
        help=f"Variant name, repeatable (default: {RECORDED_NAME}); see --list-variants.",
    )
    cmd.add_argument(
        "--max-cost",
        type=_non_negative_float,
        default=DEFAULT_MAX_COST_USD,
        help="Estimated USD limit over the whole run: the next call is refused when its "
        "conservative estimate would pass it, so one call that uses more tokens than "
        f"estimated can still exceed it (default {DEFAULT_MAX_COST_USD}).",
    )
    cmd.add_argument("--json-out", default=None, help="Optional path for the full JSON report.")
    cmd.add_argument(
        "--snapshot",
        default=None,
        help="MatchSnapshot JSON providing the roster cap numbers (required for Gemini variants).",
    )
    cmd.add_argument(
        "--tracked-cap-color",
        default=None,
        help="Override the expected cap color recorded in each event's ocr block.",
    )
    cmd.add_argument(
        "--opponent-cap-color",
        default=None,
        help="Override the opponent cap color recorded in each event's ocr block.",
    )
    cmd.add_argument("--env-file", default=None, help=_ENV_FILE_HELP)
    cmd.add_argument(
        "--list-variants",
        action="store_true",
        help="Print the available variants and exit (no API calls).",
    )
    cmd.add_argument(
        "--list-unlabelled",
        action="store_true",
        help="List the sheets still missing a visibleCap label and exit (no API calls).",
    )
    cmd.add_argument(
        "--init-labels",
        action="store_true",
        help="Create or extend --crop-labels with null placeholders for every sheet, keeping "
        "existing labels (no API calls).",
    )


def _fail(message: str) -> int:
    print(f"Error: {message}", file=sys.stderr)
    return _USAGE_ERROR


def run_benchmark_cap_ocr(
    args: argparse.Namespace,
    load_settings: SettingsLoader,
    client: Any = None,
) -> int:
    """Run ``benchmark-cap-ocr``; returns the process exit code.

    Args:
        args: Parsed arguments.
        load_settings: Loads ``Settings`` from ``--env-file``; called only for Gemini variants.
        client: Optional Gemini client replacing the real one (tests).
    """
    if args.list_variants:
        print("\n".join(format_variant_list()))
        return 0
    if args.debug_dir is None or args.crop_labels is None:
        return _fail("--debug-dir and --crop-labels are required.")
    debug_dir = Path(args.debug_dir)
    if not debug_dir.is_dir():
        return _fail(f"debug directory not found: {debug_dir.resolve()}")
    labels_path = Path(args.crop_labels)
    if args.init_labels or args.list_unlabelled:
        return _run_label_helpers(args, debug_dir, labels_path)
    return _run_benchmark(args, debug_dir, labels_path, load_settings, client)


def _run_label_helpers(args: argparse.Namespace, debug_dir: Path, labels_path: Path) -> int:
    """``--init-labels`` and ``--list-unlabelled``; both are offline."""
    try:
        if args.init_labels:
            result = init_labels(debug_dir, labels_path)
            print(
                f"Wrote {result.path.resolve()}: {len(result.added)} placeholder(s) added, "
                f"{result.kept} existing label(s) kept."
            )
        if args.list_unlabelled:
            _print_unlabelled(debug_dir, labels_path)
    except (CropLabelError, OSError) as exc:
        return _fail(str(exc))
    return 0


def _print_unlabelled(debug_dir: Path, labels_path: Path) -> None:
    labels = load_crop_labels(labels_path) if labels_path.is_file() else None
    unlabelled = list_unlabelled(debug_dir, labels)
    for name in unlabelled:
        print(name)
    print(f"{len(unlabelled)} unlabelled sheet(s).")


def _load_roster(snapshot_path: str | None) -> tuple[int, ...] | None:
    """Sorted roster cap numbers of ``--snapshot``; ``None`` without one."""
    if snapshot_path is None:
        return None
    snapshot = load_snapshot_file(Path(snapshot_path))
    return tuple(sorted({entry.number for entry in snapshot.lineup}))


def _resolve_gemini_access(
    variants: list[BenchmarkVariant],
    env_file: str | None,
    load_settings: SettingsLoader,
    client: Any,
) -> tuple[dict[str, dict[str, float]], GeminiAccess] | None:
    """Pricing and API access; settings are read only when a variant is paid."""
    if not any(variant.uses_gemini for variant in variants):
        return parse_gemini_model_pricing(None), GeminiAccess()
    settings = load_settings(env_file)
    if settings is None:
        return None
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    access = GeminiAccess(
        api_key=settings.gemini_api_key,
        client=client,
        timeout_sec=settings.gemini_request_timeout_sec,
        rpm=settings.gemini_pass2_rpm,
        max_retries=settings.gemini_max_retries,
        retry_base_sec=settings.gemini_retry_base_sec,
    )
    return settings.resolved_gemini_model_pricing, access


def _load_inputs(
    args: argparse.Namespace, debug_dir: Path, labels_path: Path
) -> BenchmarkInputs | str:
    """Labels and roster of the run, or an error message."""
    if not labels_path.is_file():
        return (
            f"crop labels file not found: {labels_path.resolve()} (create it with --init-labels)."
        )
    try:
        labels: dict[str, CropLabel] = load_crop_labels(labels_path)
        roster = _load_roster(args.snapshot)
    except (CropLabelError, SnapshotSourceError) as exc:
        return str(exc)
    return BenchmarkInputs(
        debug_dir=debug_dir,
        labels=labels,
        allowed_cap_numbers=roster,
        tracked_cap_color=args.tracked_cap_color,
        opponent_cap_color=args.opponent_cap_color,
    )


def _run_benchmark(
    args: argparse.Namespace,
    debug_dir: Path,
    labels_path: Path,
    load_settings: SettingsLoader,
    client: Any,
) -> int:
    try:
        variants = resolve_variants(args.variant or [RECORDED_NAME])
    except UnknownVariantError as exc:
        return _fail(str(exc))
    inputs = _load_inputs(args, debug_dir, labels_path)
    if isinstance(inputs, str):
        return _fail(inputs)
    conflict = _report_destination_conflict(args, debug_dir, labels_path)
    if conflict is not None:
        return _fail(conflict)
    resolved = _resolve_gemini_access(variants, args.env_file, load_settings, client)
    if resolved is None:
        return _USAGE_ERROR
    pricing, access = resolved
    try:
        report = CapOcrBenchmark(inputs, pricing, args.max_cost, access).run(variants)
    except BenchmarkConfigError as exc:
        return _fail(str(exc))
    print("\n".join(report.format_table()))
    return _write_json_out(args.json_out, report)


def _report_destination_conflict(
    args: argparse.Namespace, debug_dir: Path, labels_path: Path
) -> str | None:
    """An error message when ``--json-out`` is one of the benchmark inputs, else ``None``.

    Compared through symlinks and hard links, before any paid call is made.
    """
    if args.json_out is None:
        return None
    destination = Path(args.json_out).resolve()
    if not destination.exists():
        return None
    inputs = [labels_path, *debug_dir.glob("event_*_pass2.json")]
    inputs += [debug_dir / name for name in list_sheet_names(debug_dir)]
    if args.snapshot is not None:
        inputs.append(Path(args.snapshot))
    # Settings are read from --env-file, or from ./.env when it is not given.
    inputs.append(Path(args.env_file) if args.env_file else Path(".env"))
    if any(path.exists() and destination.samefile(path) for path in inputs):
        return f"--json-out must not overwrite a benchmark input: {destination}"
    return None


def _write_json_out(json_out: str | None, report: Any) -> int:
    if json_out is None:
        return 0
    try:
        write_report(report, Path(json_out))
    except OSError as exc:
        return _fail(f"cannot write the report: {exc}")
    print(f"Report written to {Path(json_out).resolve()}")
    return 0
