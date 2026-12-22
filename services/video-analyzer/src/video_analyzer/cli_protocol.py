"""``parse-protocol`` CLI (#273): read and validate a paper protocol scan from the terminal."""

from __future__ import annotations

import argparse
import base64
import json
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from uuid import UUID

from pydantic import ValidationError

from video_analyzer.config import Settings
from video_analyzer.schemas.draft import GeminiStageUsageDiagnostics
from video_analyzer.schemas.request import MatchStudioSnapshot
from video_analyzer.snapshot_source import (
    SnapshotSourceError,
    fetch_studio_snapshot,
    load_studio_snapshot_file,
)
from video_analyzer.studio.protocol_image import (
    MAX_PROTOCOL_IMAGE_BYTES,
    ProtocolImage,
    ProtocolImageError,
    verify_protocol_image,
)
from video_analyzer.studio.protocol_models import (
    CAP_COLORS,
    CapColor,
    ParsedProtocolEvent,
    ProtocolChecksumResult,
    ProtocolParseRequest,
    ProtocolParseResponse,
    ProtocolTeamScoreSummary,
    ProtocolUnplacedRosterHint,
)
from video_analyzer.studio.protocol_parser import ProtocolParserError, build_protocol_parser

PARSE_PROTOCOL_COMMAND: str = "parse-protocol"
_PARSER_FAILURE_EXIT_CODE: int = 1
_USAGE_ERROR_EXIT_CODE: int = 2
_UNKNOWN = "?"
_DEFAULT_ENV_FILE = ".env"


def add_parse_protocol_parser(subparsers: argparse._SubParsersAction) -> None:
    """Register the ``parse-protocol`` command."""
    cmd = subparsers.add_parser(
        PARSE_PROTOCOL_COMMAND,
        help=(
            "Read a photo or scan of the FWP Ukraine paper protocol with Gemini Vision (one paid "
            "request), run the 4 deterministic checksums and list the rows to review."
        ),
    )
    cmd.add_argument("--image", required=True, help="Protocol photo or scan (JPEG, PNG or WebP).")
    source = cmd.add_mutually_exclusive_group(required=True)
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
    cmd.add_argument(
        "--home-cap-color",
        choices=CAP_COLORS,
        default=None,
        help="Cap color of the home team (default: detected from the team and player names).",
    )
    cmd.add_argument("--json-out", default=None, help="Optional path for the full JSON response.")
    cmd.add_argument(
        "--env-file",
        default=None,
        help="Path to .env configuration file (default: .env in current directory if present).",
    )


def run_parse_protocol(args: argparse.Namespace, settings: Settings) -> int:
    """Run ``parse-protocol``.

    Args:
        args: Parsed arguments.
        settings: Service settings (Gemini and .NET API access).

    Returns:
        ``0`` when the protocol was read, also when its checksums report problems; ``1`` when
        Gemini failed; ``2`` on unusable input or an unwritable ``--json-out``.
    """
    try:
        json_out = _prepare_json_out(args)
        request = _build_request(args, settings)
    except (SnapshotSourceError, ProtocolImageError, OSError) as exc:
        return _fail(str(exc), _USAGE_ERROR_EXIT_CODE)
    except ValidationError as exc:
        return _fail(f"invalid protocol request: {exc.errors()[0]['msg']}", _USAGE_ERROR_EXIT_CODE)
    try:
        response = build_protocol_parser(settings).parse(request)
    except ProtocolParserError as exc:
        return _fail(str(exc), _PARSER_FAILURE_EXIT_CODE)
    # Saved before anything is printed: the response is already paid for.
    exit_code = _write_json(json_out, response)
    _print_lines(format_protocol_summary(response, request.studio_snapshot))
    return exit_code


def _build_request(args: argparse.Namespace, settings: Settings) -> ProtocolParseRequest:
    """Check the free inputs first, so a bad path never costs an HTTP or Gemini request."""
    image = _load_image(Path(args.image))
    return ProtocolParseRequest(
        studio_snapshot=_load_snapshot(args, settings),
        image_base64=base64.b64encode(image.data).decode("ascii"),
        image_mime_type=image.mime_type,
        home_cap_color_hint=args.home_cap_color,
    )


def _load_image(path: Path) -> ProtocolImage:
    """Read and verify the image; operators may keep their scans in any folder."""
    resolved = path.resolve()
    if not resolved.is_file():
        raise ProtocolImageError(f"protocol image not found: {resolved}")
    with resolved.open("rb") as handle:
        # One byte above the limit is enough for the size check of verify_protocol_image.
        data = handle.read(MAX_PROTOCOL_IMAGE_BYTES + 1)
    return verify_protocol_image(data)


def _load_snapshot(args: argparse.Namespace, settings: Settings) -> MatchStudioSnapshot:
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


def _prepare_json_out(args: argparse.Namespace) -> Path | None:
    """Resolve ``--json-out`` before the paid request.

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
    inputs = [args.image, args.snapshot, env_file]
    if destination.exists() and any(_is_same_file(destination, name) for name in inputs):
        raise FileExistsError(f"--json-out must not overwrite an input file: {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    return destination


def _is_same_file(destination: Path, name: str | None) -> bool:
    return name is not None and Path(name).exists() and destination.samefile(name)


def _write_json(destination: Path | None, response: ProtocolParseResponse) -> int:
    if destination is None:
        return 0
    payload = response.model_dump(mode="json", by_alias=True)
    try:
        destination.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        return _fail(f"cannot write the protocol JSON: {exc}", _USAGE_ERROR_EXIT_CODE)
    _print_lines([f"Protocol JSON written to {destination}"])
    return 0


def _fail(message: str, exit_code: int) -> int:
    print(f"Error: {_encodable(message, sys.stderr.encoding)}", file=sys.stderr)
    return exit_code


def _print_lines(lines: Iterable[str]) -> None:
    for line in lines:
        print(_encodable(line, sys.stdout.encoding))


def _encodable(text: str, encoding: str | None) -> str:
    """Replace characters the stream cannot encode.

    The summary contains Cyrillic codes and names, and a redirected Windows stream uses a legacy
    code page: without this the output of an already paid request would be lost to an exception.
    """
    codec = encoding or "utf-8"
    return text.encode(codec, errors="replace").decode(codec)


# --------------------------------------------------------------------- summary


def format_protocol_summary(
    response: ProtocolParseResponse, snapshot: MatchStudioSnapshot
) -> list[str]:
    """Format the readable summary: teams, scores, checksums, issues and rows to review.

    Roster fouls without a timeline row are listed only when there are any.
    """
    report = response.validation
    flagged = [event for event in response.events if event.needs_review]
    verdict = "VALID" if report.is_valid else "NEEDS CORRECTION"
    return [
        f"Protocol: {verdict} ({report.error_count} error(s), {report.warning_count} warning(s))",
        *_format_teams(response, snapshot),
        "Score (White-Blue):",
        *_format_scores(response),
        "Checksums:",
        *(_format_checksum(result) for result in report.checksums),
        f"Issues: {len(report.issues) or 'none'}",
        *(f"  [{issue.severity}] {issue.code}: {issue.message}" for issue in report.issues),
        f"Rows to review: {len(flagged)} of {len(response.events)}",
        *(_format_row(event) for event in flagged),
        *_format_unplaced_hints(response.unplaced_roster_hints),
        _format_usage(response.gemini_usage),
    ]


def _format_teams(response: ProtocolParseResponse, snapshot: MatchStudioSnapshot) -> list[str]:
    mapping = response.cap_color_mapping
    return [
        f"Teams (source: {mapping.source}, confidence {mapping.confidence:.2f}):",
        f"  Home {snapshot.teams.home.name}: {mapping.home_cap_color} caps",
        f"  Guest {snapshot.teams.guest.name}: {mapping.guest_cap_color} caps",
    ]


def _format_scores(response: ProtocolParseResponse) -> list[str]:
    summary = response.score_summary
    white, blue = summary.white, summary.blue
    periods = max(len(white.goals_by_period), len(blue.goals_by_period))
    by_period = ", ".join(
        f"P{index + 1} {_format_pair(_goals_at(white, index), _goals_at(blue, index))}"
        for index in range(periods)
    )
    last = next((e.running_score for e in reversed(response.events) if e.running_score), None)
    return [
        f"  Result table: {_format_pair(white.total_goals, blue.total_goals)}"
        + (f" ({by_period})" if by_period else ""),
        f"  Last running score: {last or _UNKNOWN}",
    ]


def _goals_at(summary: ProtocolTeamScoreSummary, index: int) -> int | None:
    goals = summary.goals_by_period
    return goals[index] if index < len(goals) else None


def _format_pair(white: int | None, blue: int | None) -> str:
    return f"{_or_unknown(white)}-{_or_unknown(blue)}"


def _or_unknown(value: int | CapColor | None) -> str:
    return _UNKNOWN if value is None else str(value)


def _format_checksum(result: ProtocolChecksumResult) -> str:
    verdict = "PASS" if result.passed else "FAIL"
    return (
        f"  [{verdict}] {result.name} "
        f"({result.error_count} error(s), {result.warning_count} warning(s))"
    )


def _format_row(event: ParsedProtocolEvent) -> str:
    cap = "team" if event.is_team_event else f"#{_or_unknown(event.cap_number)}"
    return (
        f"  row {event.row_index}: P{event.period_number} {event.clock or _UNKNOWN} "
        f"{_or_unknown(event.cap_color)} {cap} {event.action_code} "
        f"{event.running_score or '-'} -> {', '.join(event.issue_codes)}"
    )


def _format_unplaced_hints(hints: Sequence[ProtocolUnplacedRosterHint]) -> list[str]:
    if not hints:
        return []
    return ["Unplaced roster hints:", *(_format_unplaced_hint(hint) for hint in hints)]


def _format_unplaced_hint(hint: ProtocolUnplacedRosterHint) -> str:
    return (
        f"  {hint.team_side} {hint.cap_color} #{hint.cap_number}: {hint.count} x {hint.kind} "
        f"-> {hint.reason}"
    )


def _format_usage(usage: GeminiStageUsageDiagnostics) -> str:
    cost = usage.estimated_cost
    amount = None if cost is None else cost.total_cost_usd
    cost_text = "unavailable" if amount is None else f"~${amount:.6f} USD"
    tokens = _or_unknown(usage.usage.total_tokens)
    return f"Gemini usage: model={usage.model}, total={tokens} tokens, est_cost={cost_text}."
