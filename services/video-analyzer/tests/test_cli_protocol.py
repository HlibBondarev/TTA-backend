"""``parse-protocol`` CLI with a mocked parser (no API calls)."""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.protocol_support import (
    FakeProtocolParser,
    image_bytes,
    player,
    sheet_payload,
    studio_payload,
)
from video_analyzer import cli_protocol, snapshot_source
from video_analyzer.cli import main as cli_main
from video_analyzer.config import INTERNAL_API_KEY_HEADER
from video_analyzer.studio import protocol_image
from video_analyzer.studio.protocol_parser import (
    ProtocolExtractionError,
    ProtocolParserUnavailableError,
)

MATCH_ID = "30000000-0000-0000-0000-000000000001"


@pytest.fixture
def files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Valid input files in an isolated directory without any real settings."""
    monkeypatch.chdir(tmp_path)
    for name in ("TTA_API_BASE_URL", "INTERNAL_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    image, snapshot = tmp_path / "scan.png", tmp_path / "studio.json"
    image.write_bytes(image_bytes("PNG"))
    snapshot.write_text(json.dumps(studio_payload()), encoding="utf-8")
    return {"image": image, "snapshot": snapshot, "out": tmp_path / "out" / "protocol.json"}


def _use_parser(monkeypatch: pytest.MonkeyPatch, parser: FakeProtocolParser) -> FakeProtocolParser:
    monkeypatch.setattr(cli_protocol, "build_protocol_parser", lambda _: parser)
    return parser


def _args(files: dict[str, Path], *extra: str) -> list[str]:
    source = [] if "--match-id" in extra else ["--snapshot", str(files["snapshot"])]
    return ["parse-protocol", "--image", str(files["image"]), *source, *extra]


def test_clean_protocol_prints_the_summary_and_writes_the_json(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = _use_parser(monkeypatch, FakeProtocolParser())

    exit_code = cli_main(_args(files, "--json-out", str(files["out"])))

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "Protocol: VALID (0 error(s), 0 warning(s))" in out
    assert "Teams (source: team_name_match, confidence 1.00):" in out
    assert "Home Динамо Львів: white caps" in out
    assert "Guest Харків Політехнік: blue caps" in out
    assert "Result table: 6-4 (P1 2-1, P2 2-1, P3 0-1, P4 2-1)" in out
    assert "Last running score: 6-4" in out
    assert out.count("[PASS]") == 4
    assert "Rows to review: 0 of 22" in out
    assert "Unplaced roster hints" not in out
    assert "model=fake-model, total=1234 tokens" in out
    # The MIME type comes from the image content, not from the file extension.
    assert parser.images[0].mime_type == "image/png"
    saved = json.loads(files["out"].read_text(encoding="utf-8"))
    assert saved["validation"]["isValid"] is True
    assert saved["events"][1]["actionCode"] == "Г"


def test_flagged_rows_and_failed_checksums_are_listed_with_exit_code_zero(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet = sheet_payload()
    sheet["events"][8]["action_code"] = "UNKNOWN"
    sheet["events"][10]["clock"] = "7:12"
    player(sheet, "blue", 9)["goals_by_period"][1] = 2
    _use_parser(monkeypatch, FakeProtocolParser(sheet))

    exit_code = cli_main(_args(files, "--home-cap-color", "blue"))

    out = capsys.readouterr().out
    assert exit_code == 0
    assert "Protocol: NEEDS CORRECTION" in out
    assert "source: hint" in out
    assert "[FAIL] clock_monotonic" in out
    assert "[FAIL] player_goal_tallies" in out
    assert "[PASS] running_score_continuity" in out
    assert "row 10: P2 7:12 white #2 Г 3-2 -> CLOCK_NON_MONOTONIC" in out
    assert "row 8: P2 6:20 blue #8 UNKNOWN - -> UNKNOWN_ACTION_CODE" in out


def test_unplaced_roster_hints_are_listed(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sheet = sheet_payload()
    player(sheet, "blue", 14)["foul_marks"] = ["X"]
    player(sheet, "white", 15)["foul_marks"] = ["П", "П"]
    _use_parser(monkeypatch, FakeProtocolParser(sheet))

    exit_code = cli_main(_args(files))

    lines = capsys.readouterr().out.splitlines()
    start = lines.index("Unplaced roster hints:")
    assert exit_code == 0
    assert lines[start + 1 : start + 3] == [
        "  home white #15: 2 x penalty -> White #15: 2 foul mark(s) of the roster have no "
        "timeline row (timeline none, roster 2 П).",
        "  guest blue #14: 1 x exclusion -> Blue #14: 1 foul mark(s) of the roster have no "
        "timeline row (timeline none, roster 1 X).",
    ]
    assert lines[start + 3].startswith("Gemini usage:")


def test_match_id_fetches_the_studio_snapshot_with_the_configured_key(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=studio_payload())

    real_client = httpx.Client
    monkeypatch.setattr(
        snapshot_source.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    _use_parser(monkeypatch, FakeProtocolParser())
    env_file = files["image"].parent / "custom.env"
    env_file.write_text("INTERNAL_API_KEY=cli-key-273\n", encoding="utf-8")
    source = ["--match-id", MATCH_ID, "--api-base-url", "http://127.0.0.1:5000"]

    exit_code = cli_main(_args(files, *source, "--env-file", str(env_file)))

    assert exit_code == 0
    assert captured[0].url.path == f"/api/matches/{MATCH_ID}/studio-snapshot"
    assert captured[0].headers[INTERNAL_API_KEY_HEADER] == "cli-key-273"


def _break_image(files: dict[str, Path]) -> None:
    files["image"].write_bytes(b"not an image")


def _remove_image(files: dict[str, Path]) -> None:
    files["image"].unlink()


def _break_snapshot(files: dict[str, Path]) -> None:
    files["snapshot"].write_text("{}", encoding="utf-8")


@pytest.mark.parametrize(
    ("prepare", "extra", "message"),
    [
        (_break_image, [], "corrupt"),
        (_remove_image, [], "protocol image not found"),
        (_break_snapshot, [], "studio-snapshot contract"),
        (None, ["--match-id", MATCH_ID], "--api-base-url"),
        (None, ["--json-out", "scan.png"], "must not overwrite an input file"),
        (None, ["--json-out", "studio.json"], "must not overwrite an input file"),
        (None, ["--json-out", "."], "is a directory"),
        (None, ["--env-file", "missing.env"], "env file not found"),
    ],
)
def test_unusable_input_exits_with_2_before_the_paid_request(
    files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    prepare: Any,
    extra: list[str],
    message: str,
) -> None:
    parser = _use_parser(monkeypatch, FakeProtocolParser())
    if prepare is not None:
        prepare(files)

    exit_code = cli_main(_args(files, *extra))

    err = capsys.readouterr().err
    assert exit_code == 2
    assert err.startswith("Error:")
    assert message in err
    assert parser.images == []


@pytest.mark.parametrize("env_file", ["custom.env", " custom.env "])
def test_json_out_never_overwrites_the_loaded_env_file(
    files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env_file: str,
) -> None:
    parser = _use_parser(monkeypatch, FakeProtocolParser())
    loaded = files["image"].parent / "custom.env"
    loaded.write_text("INTERNAL_API_KEY=cli-key-273\n", encoding="utf-8")

    exit_code = cli_main(_args(files, "--env-file", env_file, "--json-out", "custom.env"))

    assert exit_code == 2
    assert "must not overwrite an input file" in capsys.readouterr().err
    assert loaded.read_text(encoding="utf-8") == "INTERNAL_API_KEY=cli-key-273\n"
    assert parser.images == []


def test_oversized_image_is_rejected_without_reading_all_of_it(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    limit = 10
    sizes: list[int] = []

    def verify(data: bytes) -> protocol_image.ProtocolImage:
        sizes.append(len(data))
        return protocol_image.verify_protocol_image(data)

    monkeypatch.setattr(cli_protocol, "verify_protocol_image", verify)
    for module in (cli_protocol, protocol_image):
        monkeypatch.setattr(module, "MAX_PROTOCOL_IMAGE_BYTES", limit)
    parser = _use_parser(monkeypatch, FakeProtocolParser())

    assert cli_main(_args(files)) == 2
    assert "exceeds 15 MiB" in capsys.readouterr().err
    assert sizes == [limit + 1]
    assert parser.images == []


@pytest.mark.parametrize("sources", [[], ["--snapshot", "a.json", "--match-id", MATCH_ID]])
def test_exactly_one_snapshot_source_is_required(sources: list[str]) -> None:
    with pytest.raises(SystemExit) as exc_info:
        cli_main(["parse-protocol", "--image", "scan.png", *sources])

    assert exc_info.value.code == 2


@pytest.mark.parametrize(
    "error",
    [
        ProtocolExtractionError("Gemini rejected the protocol request."),
        ProtocolParserUnavailableError("Gemini is temporarily unavailable."),
    ],
)
def test_parser_failure_exits_with_1(
    files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    error: Exception,
) -> None:
    _use_parser(monkeypatch, FakeProtocolParser(error=error))

    exit_code = cli_main(_args(files, "--json-out", str(files["out"])))

    assert exit_code == 1
    assert capsys.readouterr().err == f"Error: {error}\n"
    assert not files["out"].exists()


def test_summary_survives_a_legacy_console_code_page(
    files: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_parser(monkeypatch, FakeProtocolParser())
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))

    exit_code = cli_main(_args(files))

    sys.stdout.flush()
    assert exit_code == 0
    assert b"Home ?????? ?????: white caps" in raw.getvalue()
