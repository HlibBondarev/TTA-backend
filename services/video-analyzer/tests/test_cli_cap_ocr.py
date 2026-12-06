"""``benchmark-cap-ocr`` CLI: parsing, free helper modes and end-to-end runs with a fake client."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.cap_ocr_support import (
    FakeGeminiClient,
    constant_reply,
    pass2_record,
    write_debug_dir,
    write_labels,
)
from tests.support import SAMPLE_SNAPSHOT_PATH
from video_analyzer.cli import build_parser
from video_analyzer.cli import main as cli_main
from video_analyzer.cli_cap_ocr import run_benchmark_cap_ocr
from video_analyzer.config import Settings
from video_analyzer.eval.cap_ocr_labels import CropLabel, load_crop_labels
from video_analyzer.snapshot_source import load_snapshot_file

COMMAND = "benchmark-cap-ocr"


def _settings(_env_file: str | None) -> Settings:
    return Settings(_env_file=None, internal_api_key="test-key", gemini_api_key="fake-key")


def _no_settings(_env_file: str | None) -> Settings | None:
    raise AssertionError("settings must not be loaded for a free mode")


def _args(*argv: str) -> Any:
    return build_parser().parse_args([COMMAND, *argv])


def _setup(tmp_path: Path, caps: tuple[int | str | None, ...] = (6, 8)) -> tuple[Path, Path]:
    events = {index: pass2_record(index, cap=6) for index in range(1, len(caps) + 1)}
    debug_dir = write_debug_dir(tmp_path / "debug", events)
    labels = {index: CropLabel(cap, "white") for index, cap in enumerate(caps, start=1)}
    return debug_dir, write_labels(tmp_path / "labels.json", labels)


def _roster_cap() -> int:
    return sorted({entry.number for entry in load_snapshot_file(SAMPLE_SNAPSHOT_PATH).lineup})[0]


def test_parser_defaults() -> None:
    args = _args("--debug-dir", "d", "--crop-labels", "l.json")

    assert args.command == COMMAND
    assert args.max_cost == 1.0
    assert args.variant is None
    assert args.json_out is None
    assert args.snapshot is None
    assert args.tracked_cap_color is None
    assert args.opponent_cap_color is None
    assert args.list_variants is False
    assert args.list_unlabelled is False
    assert args.init_labels is False


def test_parser_collects_repeatable_variants_and_overrides() -> None:
    args = _args(
        "--debug-dir",
        "d",
        "--crop-labels",
        "l.json",
        "--variant",
        "recorded",
        "--variant",
        "flash_lite_strict",
        "--max-cost",
        "0.25",
        "--json-out",
        "r.json",
        "--snapshot",
        "s.json",
        "--tracked-cap-color",
        "white",
        "--opponent-cap-color",
        "blue",
        "--env-file",
        "e",
    )

    assert args.variant == ["recorded", "flash_lite_strict"]
    assert args.max_cost == 0.25
    assert args.tracked_cap_color == "white"
    assert args.opponent_cap_color == "blue"
    assert args.env_file == "e"


@pytest.mark.parametrize("value", ["-0.5", "nan", "inf", "abc"])
def test_parser_rejects_an_invalid_max_cost(value: str, capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exit_info:
        _args("--debug-dir", "d", "--crop-labels", "l.json", "--max-cost", value)

    assert exit_info.value.code == 2
    assert "--max-cost" in capsys.readouterr().err


def test_list_variants_needs_no_other_argument_and_no_settings(
    capsys: pytest.CaptureFixture,
) -> None:
    code = run_benchmark_cap_ocr(_args("--list-variants"), _no_settings)

    assert code == 0
    out = capsys.readouterr().out
    assert "flash_lite_default" in out
    assert "hydrogen_low_strict_filtered" in out


def test_main_dispatches_list_variants_without_a_settings_file(
    capsys: pytest.CaptureFixture,
) -> None:
    assert cli_main([COMMAND, "--list-variants"]) == 0
    assert "recorded" in capsys.readouterr().out


def test_list_unlabelled_works_before_the_label_file_exists(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None, 2: None})
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(tmp_path / "none.json"),
        "--list-unlabelled",
    )

    code = run_benchmark_cap_ocr(args, _no_settings)

    out = capsys.readouterr().out
    assert code == 0
    assert out.splitlines() == [
        "event_001_crops.jpg",
        "event_002_crops.jpg",
        "2 unlabelled sheet(s).",
    ]


def test_list_unlabelled_hides_labelled_sheets(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path, (6, None, "unreadable"))
    args = _args("--debug-dir", str(debug_dir), "--crop-labels", str(labels), "--list-unlabelled")

    assert run_benchmark_cap_ocr(args, _no_settings) == 0

    assert capsys.readouterr().out.splitlines() == ["event_002_crops.jpg", "1 unlabelled sheet(s)."]


def test_init_labels_creates_then_merges_without_overwriting(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None, 2: None})
    labels_path = tmp_path / "eval" / "labels.json"
    argv = ["--debug-dir", str(debug_dir), "--crop-labels", str(labels_path), "--init-labels"]

    assert run_benchmark_cap_ocr(_args(*argv), _no_settings) == 0
    labels = load_crop_labels(labels_path)
    assert sorted(labels) == ["event_001_crops.jpg", "event_002_crops.jpg"]

    payload = json.loads(labels_path.read_text(encoding="utf-8"))
    payload["sheets"]["event_001_crops.jpg"]["visibleCap"] = 6
    labels_path.write_text(json.dumps(payload), encoding="utf-8")
    write_debug_dir(debug_dir, {3: None})
    capsys.readouterr()

    assert run_benchmark_cap_ocr(_args(*argv), _no_settings) == 0

    merged = load_crop_labels(labels_path)
    assert merged["event_001_crops.jpg"].visible_cap == 6
    assert sorted(merged) == [f"event_00{i}_crops.jpg" for i in (1, 2, 3)]
    assert "1 placeholder(s) added, 2 existing label(s) kept" in capsys.readouterr().out


def test_init_labels_then_list_unlabelled_in_one_call(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None})
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(tmp_path / "l.json"),
        "--init-labels",
        "--list-unlabelled",
    )

    assert run_benchmark_cap_ocr(args, _no_settings) == 0

    assert "event_001_crops.jpg" in capsys.readouterr().out


def test_a_malformed_label_file_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path)
    labels.write_text(
        json.dumps({"schemaVersion": 1, "sheets": {"event_001_crops.jpg": {"visibleCap": 0}}})
    )
    args = _args(
        "--debug-dir", str(debug_dir), "--crop-labels", str(labels), "--variant", "recorded"
    )

    assert run_benchmark_cap_ocr(args, _no_settings) == 2

    assert "visibleCap" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ["--crop-labels", "l.json"],
        ["--debug-dir", "d"],
        ["--debug-dir", "/definitely/not/here", "--crop-labels", "l.json"],
    ],
)
def test_missing_or_invalid_inputs_exit_with_a_usage_error(argv: list[str]) -> None:
    assert run_benchmark_cap_ocr(_args(*argv), _no_settings) == 2


def test_missing_label_file_points_to_init_labels(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir = write_debug_dir(tmp_path / "debug", {1: None})
    args = _args("--debug-dir", str(debug_dir), "--crop-labels", str(tmp_path / "nope.json"))

    assert run_benchmark_cap_ocr(args, _no_settings) == 2

    assert "--init-labels" in capsys.readouterr().err


def test_unknown_variant_is_a_usage_error(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    debug_dir, labels = _setup(tmp_path)
    args = _args("--debug-dir", str(debug_dir), "--crop-labels", str(labels), "--variant", "x")

    assert run_benchmark_cap_ocr(args, _no_settings) == 2

    assert "unknown variant 'x'" in capsys.readouterr().err


def test_default_run_scores_the_recorded_variant_offline(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path, (6, 8, None))
    out = tmp_path / "report.json"

    code = cli_main(
        [
            COMMAND,
            "--debug-dir",
            str(debug_dir),
            "--crop-labels",
            str(labels),
            "--json-out",
            str(out),
        ]
    )

    assert code == 0
    printed = capsys.readouterr().out
    assert "recorded" in printed
    assert "1 unlabelled skipped" in printed
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [v["name"] for v in report["variants"]] == ["recorded"]
    assert report["unlabelledSkipped"] == 1
    assert report["totalSpentUsd"] == 0.0


def test_gemini_run_end_to_end_with_a_fake_client(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path, (6, 8))
    out = tmp_path / "out" / "report.json"
    client = FakeGeminiClient(constant_reply(_roster_cap()))
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--json-out",
        str(out),
        "--variant",
        "recorded",
        "--variant",
        "flash_lite_strict",
        "--variant",
        "flash36_minimal_default",
    )

    code = run_benchmark_cap_ocr(args, _settings, client)

    assert code == 0
    assert [c.model for c in client.calls] == ["gemini-3.5-flash-lite"] * 2 + [
        "gemini-3.6-flash"
    ] * 2
    printed = capsys.readouterr().out
    for name in ("recorded", "flash_lite_strict", "flash36_minimal_default"):
        assert name in printed
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [v["usage"]["calls"] for v in report["variants"]] == [0, 2, 2]
    assert report["totalSpentUsd"] > 0.0
    assert report["stoppedByBudget"] is False


def test_gemini_run_without_a_snapshot_fails_before_any_call(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path)
    client = FakeGeminiClient(constant_reply(6))
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--variant",
        "flash_lite_default",
    )

    assert run_benchmark_cap_ocr(args, _settings, client) == 2

    assert client.calls == []
    assert "--snapshot" in capsys.readouterr().err


def test_gemini_run_with_an_unreadable_snapshot_is_a_clean_error(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path)
    bad = tmp_path / "snapshot.json"
    bad.write_text("{", encoding="utf-8")
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--snapshot",
        str(bad),
        "--variant",
        "flash_lite_default",
    )

    assert run_benchmark_cap_ocr(args, _settings, FakeGeminiClient(constant_reply(6))) == 2

    assert "not valid JSON" in capsys.readouterr().err


def test_unavailable_settings_end_the_run_with_a_usage_error(tmp_path: Path) -> None:
    debug_dir, labels = _setup(tmp_path)
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--variant",
        "flash_lite_default",
    )

    assert run_benchmark_cap_ocr(args, lambda _env: None) == 2


def test_budget_stop_still_prints_the_table_and_writes_the_json_report(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path, (6, 8, 6))
    out = tmp_path / "report.json"
    client = FakeGeminiClient(constant_reply(_roster_cap()))
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--json-out",
        str(out),
        "--variant",
        "recorded",
        "--variant",
        "flash_lite_default",
        "--max-cost",
        "0.005",
    )

    code = run_benchmark_cap_ocr(args, _settings, client)

    assert code == 0
    assert len(client.calls) < 3
    assert "STOPPED BY BUDGET" in capsys.readouterr().out
    report = json.loads(out.read_text(encoding="utf-8"))
    recorded, gemini = report["variants"]
    assert recorded["usage"]["stoppedByBudget"] is False
    assert recorded["scoredSheets"] == 3
    assert gemini["usage"]["stoppedByBudget"] is True
    assert report["stoppedByBudget"] is True
    assert report["totalSpentUsd"] <= 0.005
    assert len(gemini["rows"]) == len(client.calls)


def test_an_unwritable_json_out_is_reported_after_the_table(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    args = _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--json-out",
        str(blocker / "report.json"),
    )

    assert run_benchmark_cap_ocr(args, _no_settings) == 2

    captured = capsys.readouterr()
    assert "recorded" in captured.out
    assert "cannot write the report" in captured.err


def _json_out_args(debug_dir: Path, labels: Path, json_out: Path, *extra: str) -> Any:
    return _args(
        "--debug-dir",
        str(debug_dir),
        "--crop-labels",
        str(labels),
        "--json-out",
        str(json_out),
        *extra,
    )


def test_json_out_must_not_overwrite_the_label_file(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    debug_dir, labels = _setup(tmp_path)
    before = labels.read_text(encoding="utf-8")

    code = run_benchmark_cap_ocr(_json_out_args(debug_dir, labels, labels), _no_settings)

    assert code == 2
    assert "must not overwrite" in capsys.readouterr().err
    assert labels.read_text(encoding="utf-8") == before


def test_json_out_must_not_overwrite_a_pass2_record_or_a_crop_sheet(tmp_path: Path) -> None:
    debug_dir, labels = _setup(tmp_path)

    for target in (debug_dir / "event_001_pass2.json", debug_dir / "event_001_crops.jpg"):
        assert run_benchmark_cap_ocr(_json_out_args(debug_dir, labels, target), _no_settings) == 2


def test_json_out_must_not_overwrite_the_snapshot_even_through_a_hard_link(
    tmp_path: Path,
) -> None:
    debug_dir, labels = _setup(tmp_path)
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(SAMPLE_SNAPSHOT_PATH.read_text(encoding="utf-8"), encoding="utf-8")
    alias = tmp_path / "alias.json"
    os.link(snapshot, alias)
    args = _json_out_args(debug_dir, labels, alias, "--snapshot", str(snapshot))

    assert run_benchmark_cap_ocr(args, _no_settings) == 2


def test_a_conflicting_json_out_stops_a_paid_run_before_any_call(tmp_path: Path) -> None:
    debug_dir, labels = _setup(tmp_path)
    client = FakeGeminiClient(constant_reply(6))
    args = _json_out_args(
        debug_dir,
        labels,
        labels,
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--variant",
        "flash_lite_default",
    )

    assert run_benchmark_cap_ocr(args, _settings, client) == 2

    assert client.calls == []


def test_max_cost_help_describes_an_estimated_limit(capsys: pytest.CaptureFixture) -> None:
    parser = build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args([COMMAND, "--help"])

    help_text = " ".join(capsys.readouterr().out.split())
    assert "Estimated USD limit" in help_text
    assert "can still exceed" in help_text


def test_json_out_must_not_overwrite_the_env_file(tmp_path: Path) -> None:
    debug_dir, labels = _setup(tmp_path)
    env_file = tmp_path / "settings.env"
    env_file.write_text("GEMINI_API_KEY=fake-key\n", encoding="utf-8")
    client = FakeGeminiClient(constant_reply(6))
    args = _json_out_args(
        debug_dir,
        labels,
        env_file,
        "--snapshot",
        str(SAMPLE_SNAPSHOT_PATH),
        "--env-file",
        str(env_file),
        "--variant",
        "flash_lite_default",
    )

    assert run_benchmark_cap_ocr(args, _settings, client) == 2

    assert client.calls == []
    assert env_file.read_text(encoding="utf-8") == "GEMINI_API_KEY=fake-key\n"


def test_a_distinct_json_out_is_still_allowed_next_to_an_env_file(tmp_path: Path) -> None:
    debug_dir, labels = _setup(tmp_path)
    env_file = tmp_path / "settings.env"
    env_file.write_text("x=1\n", encoding="utf-8")
    out = tmp_path / "report.json"
    args = _json_out_args(debug_dir, labels, out, "--env-file", str(env_file))

    assert run_benchmark_cap_ocr(args, _no_settings) == 0
    assert out.is_file()
