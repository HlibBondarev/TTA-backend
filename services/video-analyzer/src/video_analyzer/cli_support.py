"""Helpers shared by the Match Studio CLI commands: snapshot input and safe terminal output."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

from video_analyzer.config import Settings
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.snapshot_source import (
    SnapshotSourceError,
    fetch_studio_snapshot,
    load_studio_snapshot_file,
)

FAILURE_EXIT_CODE: int = 1
USAGE_ERROR_EXIT_CODE: int = 2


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
