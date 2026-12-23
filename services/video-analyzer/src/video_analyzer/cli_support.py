"""Helpers shared by the Match Studio CLI commands: snapshot input and safe terminal output."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel

from video_analyzer.config import Settings
from video_analyzer.schemas.draft import GeminiUsageDiagnostics
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.snapshot_source import (
    SnapshotSourceError,
    fetch_studio_snapshot,
    load_studio_snapshot_file,
)

FAILURE_EXIT_CODE: int = 1
USAGE_ERROR_EXIT_CODE: int = 2
_DEFAULT_ENV_FILE = ".env"
_NOT_AVAILABLE = "n/a"


def add_studio_snapshot_arguments(cmd: argparse.ArgumentParser, *, required: bool) -> None:
    """Add ``--snapshot``, ``--match-id`` and ``--api-base-url``."""
    source = cmd.add_mutually_exclusive_group(required=required)
    source.add_argument(
        "--snapshot",
        default=None,
        help="Path to a MatchStudioSnapshot JSON file, i.e. a saved studio-snapshot response.",
    )
    source.add_argument(
        "--match-id",
        type=UUID,
        default=None,
        help="Fetch the studio snapshot of this match over HTTP.",
    )
    cmd.add_argument(
        "--api-base-url",
        default=None,
        help="TTA .NET API base URL for the HTTP fetch (default: TTA_API_BASE_URL setting).",
    )


def add_env_file_argument(cmd: argparse.ArgumentParser) -> None:
    """Add ``--env-file``."""
    cmd.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file (default: .env in current directory if present).",
    )


def load_studio_snapshot(args: argparse.Namespace, settings: Settings) -> MatchStudioSnapshot:
    """Load the studio snapshot that the arguments point to.

    Raises:
        SnapshotSourceError: The snapshot cannot be read, fetched or validated.
    """
    if args.snapshot is not None:
        return load_studio_snapshot_file(Path(args.snapshot))
    base_url = args.api_base_url or settings.tta_api_base_url
    if not base_url:
        raise SnapshotSourceError(
            "--api-base-url (or TTA_API_BASE_URL) is required with --match-id."
        )
    return fetch_studio_snapshot(
        base_url,
        args.match_id,
        timeout_sec=settings.tta_api_timeout_sec,
        api_key=settings.internal_api_key.strip() or None,
        allow_insecure_http=settings.tta_api_allow_insecure_http,
    )


def is_same_file(destination: Path, name: str | None) -> bool:
    """Whether writing to ``destination`` would overwrite the existing file ``name``."""
    if name is None or not destination.exists():
        return False
    return Path(name).exists() and destination.samefile(name)


def add_json_out_argument(cmd: argparse.ArgumentParser, content: str) -> None:
    """Add ``--json-out``; ``content`` names what the file will hold."""
    cmd.add_argument("--json-out", default=None, help=f"Optional path for the full {content}.")


def prepare_json_out(args: argparse.Namespace, inputs: Iterable[str | None]) -> Path | None:
    """Resolve ``--json-out`` before the command does anything that costs time or money.

    Args:
        args: Parsed arguments with ``json_out`` and ``env_file``.
        inputs: Files that the command reads; the output must not overwrite them.

    Raises:
        OSError: The destination directory cannot be created, or the destination is an input file.
    """
    if args.json_out is None:
        return None
    destination = Path(args.json_out).resolve()
    if destination.is_dir():
        raise IsADirectoryError(f"--json-out is a directory: {destination}")
    # The settings loader strips --env-file, so the loaded file is the one to protect.
    env_file = (args.env_file or "").strip() or _DEFAULT_ENV_FILE
    if any(is_same_file(destination, name) for name in (*inputs, env_file)):
        raise FileExistsError(f"--json-out must not overwrite an input file: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination


def write_json(destination: Path | None, document: BaseModel, label: str) -> int:
    """Write a document to ``--json-out``, if that was given.

    Args:
        destination: Result of :func:`prepare_json_out`.
        document: API model to save.
        label: What the messages call the document.

    Returns:
        The exit code of the command.
    """
    if destination is None:
        return 0
    try:
        destination.write_text(document.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
    except OSError as exc:
        return fail(f"cannot write the {label} JSON: {exc}", USAGE_ERROR_EXIT_CODE)
    print_lines([f"{label.capitalize()} JSON written to {destination}"])
    return 0


def format_gemini_usage_summary(gemini_usage: GeminiUsageDiagnostics) -> str | None:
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
    return (
        f"Gemini usage: calls={total.call_count}, "
        f"prompt={_count(total.prompt_tokens)}, output={_count(total.candidates_tokens)}, "
        f"thoughts={_count(total.thoughts_tokens)}, total={_count(total.total_tokens)} tokens, "
        f"est_cost={cost_text}."
    )


def _count(tokens: int | None) -> str:
    return _NOT_AVAILABLE if tokens is None else str(tokens)


def fail(message: str, exit_code: int) -> int:
    """Print an error to stderr and return the exit code."""
    print(f"Error: {_encodable(message, sys.stderr.encoding)}", file=sys.stderr)
    return exit_code


def print_lines(lines: Iterable[str]) -> None:
    """Print lines to stdout, whatever encoding it has."""
    for line in lines:
        print(_encodable(line, sys.stdout.encoding), flush=True)


def _encodable(text: str, encoding: str | None) -> str:
    """Replace characters the stream cannot encode.

    The output contains Cyrillic names and paths, and a redirected Windows stream uses a legacy
    code page: without this the result of a paid or long command would be lost to an exception.
    """
    codec = encoding or "utf-8"
    return text.encode(codec, errors="replace").decode(codec)
