"""``replay-pass2`` CLI wiring (#206): arguments, safety checks, --skip-ocr and dispatch."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import pytest

from tests.support import SAMPLE_SNAPSHOT_PATH
from tests.test_orchestrator_and_api import MockDetector, MockFFmpegClient
from tests.test_pass2_replay import _live_run, live_request  # noqa: F401
from video_analyzer import cli
from video_analyzer.cli import build_parser
from video_analyzer.cli import main as cli_main
from video_analyzer.cli_pass2 import run_replay_pass2
from video_analyzer.config import Settings
from video_analyzer.detectors.counting import CountingDetector
from video_analyzer.eval.pass2_run import read_manifest
from video_analyzer.pipeline.factory import assemble_replay_orchestrator
from video_analyzer.schemas.request import AnalyzeJobRequest


class _Setup:
    """A finished live run on disk plus a replay factory that records its arguments."""

    def __init__(self, request: AnalyzeJobRequest, tmp_path: Path) -> None:
        draft, self.replay_debug_dir, _ = _live_run(request, tmp_path)
        self.tmp_path = tmp_path
        self.draft_path = tmp_path / "draft.json"
        self.draft_path.write_text(json.dumps(draft), encoding="utf-8")
        self.video = tmp_path / "match.mp4"
        self.video.write_bytes(b"video")
        self.settings = Settings(
            _env_file=None,
            internal_api_key="test-key",
            work_dir=str(tmp_path),
            pass2_phase_b_max_concurrency=1,
        )
        self.factory_calls: list[bool] = []
        self.detector: CountingDetector | None = None

    def factory(self, settings: Settings, *, skip_ocr: bool) -> Any:
        self.factory_calls.append(skip_ocr)
        orchestrator, self.detector = assemble_replay_orchestrator(
            settings,
            MockFFmpegClient(),
            MockDetector(),
            None,  # type: ignore[arg-type]
        )
        return orchestrator, self.detector

    def argv(self, *extra: str, **overrides: Path) -> list[str]:
        values = {
            "draft": self.draft_path,
            "replay_debug_dir": self.replay_debug_dir,
            "video": self.video,
            "snapshot": SAMPLE_SNAPSHOT_PATH,
            "debug_dir": self.tmp_path / "rerun_debug",
            "draft_out": self.tmp_path / "out" / "rerun_draft.json",
            **overrides,
        }
        argv = ["replay-pass2"]
        for key, value in values.items():
            argv += [f"--{key.replace('_', '-')}", str(value)]
        return [*argv, *extra]

    def run(self, *extra: str, **overrides: Path) -> int:
        args = build_parser().parse_args(self.argv(*extra, **overrides))
        return run_replay_pass2(args, self.settings, lambda usage: None, self.factory)


@pytest.fixture
def setup(live_request: AnalyzeJobRequest, tmp_path: Path) -> _Setup:  # noqa: F811
    return _Setup(live_request, tmp_path)


def test_parser_accepts_every_documented_argument() -> None:
    args = build_parser().parse_args(
        [
            "replay-pass2",
            *["--draft", "d", "--replay-debug-dir", "r", "--video", "v", "--snapshot", "s"],
            *["--debug-dir", "x", "--draft-out", "o", "--skip-ocr", "--starting-gk-cap", "1"],
        ]
    )

    assert args.skip_ocr is True
    assert args.starting_gk_cap == 1
    assert (
        build_parser()
        .parse_args(
            ["replay-pass2", *["--draft", "d", "--replay-debug-dir", "r", "--video", "v"]]
            + ["--snapshot", "s", "--debug-dir", "x", "--draft-out", "o"]
        )
        .skip_ocr
        is False
    )


def test_skip_ocr_run_writes_a_new_draft_without_touching_the_inputs(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_before = setup.draft_path.read_bytes()
    v4_before = {p: p.read_bytes() for p in setup.replay_debug_dir.rglob("*") if p.is_file()}

    status = setup.run("--skip-ocr")

    assert status == 0
    assert setup.factory_calls == [True]
    assert setup.draft_path.read_bytes() == draft_before
    assert {
        p: p.read_bytes() for p in setup.replay_debug_dir.rglob("*") if p.is_file()
    } == v4_before
    out = json.loads((setup.tmp_path / "out" / "rerun_draft.json").read_text("utf-8"))
    assert out["jobId"] != json.loads(draft_before)["jobId"]
    manifest = read_manifest(setup.tmp_path / "rerun_debug")
    assert manifest is not None
    assert str(manifest.job_id) == out["jobId"]
    assert manifest.detector_calls == setup.detector.call_count > 0  # type: ignore[union-attr]
    printed = capsys.readouterr().out
    assert f"Detector (Roboflow) calls: {manifest.detector_calls}" in printed
    assert "Gemini OCR calls: 0" in printed


@pytest.mark.parametrize(
    "overrides",
    [
        {"debug_dir": "REPLAY"},
        {"debug_dir": "INSIDE"},
        {"draft_out": "DRAFT"},
        {"draft_out": "STAGES"},
    ],
)
def test_unsafe_outputs_are_refused_before_any_work(
    setup: _Setup, capsys: pytest.CaptureFixture[str], overrides: dict[str, str]
) -> None:
    targets = {
        "REPLAY": setup.replay_debug_dir,
        "INSIDE": setup.replay_debug_dir / "rerun",
        "DRAFT": setup.draft_path,
        "STAGES": setup.replay_debug_dir / "pipeline" / "stages.json",
    }
    draft_before = setup.draft_path.read_bytes()

    status = setup.run(**{key: targets[value] for key, value in overrides.items()})

    assert status == 2
    assert setup.factory_calls == []
    assert setup.draft_path.read_bytes() == draft_before
    assert "Error:" in capsys.readouterr().err


def test_missing_inputs_and_foreign_bundles_are_reported(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    assert setup.run(video=setup.tmp_path / "absent.mp4") == 2
    assert "input file not found" in capsys.readouterr().err

    foreign = json.loads(setup.draft_path.read_text("utf-8"))
    foreign["jobId"] = str(uuid4())
    other = setup.tmp_path / "foreign.json"
    other.write_text(json.dumps(foreign), "utf-8")

    assert setup.run(draft=other) == 2
    assert "holds job" in capsys.readouterr().err
    assert not (setup.tmp_path / "rerun_debug").exists() or not list(
        (setup.tmp_path / "rerun_debug").glob("event_*")
    )


def test_a_non_empty_debug_dir_is_refused(
    setup: _Setup, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir = setup.tmp_path / "rerun_debug"
    debug_dir.mkdir()
    (debug_dir / "event_001_pass2.json").write_text("{}", encoding="utf-8")

    assert setup.run() == 2
    assert "new or empty" in capsys.readouterr().err


def test_main_dispatches_replay_pass2_with_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake_run(args: argparse.Namespace, settings: Settings, formatter: Any) -> int:
        seen.update(command=args.command, skip_ocr=args.skip_ocr, settings=settings)
        return 0

    monkeypatch.setattr(cli, "run_replay_pass2", fake_run)
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")

    status = cli_main(
        [
            "replay-pass2",
            *["--draft", "d", "--replay-debug-dir", "r", "--video", "v", "--snapshot", "s"],
            *["--debug-dir", "x", "--draft-out", "o", "--skip-ocr", "--env-file", str(env_file)],
        ]
    )

    assert status == 0
    assert seen["command"] == "replay-pass2"
    assert seen["skip_ocr"] is True
    assert isinstance(seen["settings"], Settings)


def test_counting_detector_counts_every_call_and_forwards_the_rest() -> None:
    detector = CountingDetector(MockDetector())
    frame = np.zeros((10, 10, 3), dtype=np.uint8)

    assert detector.call_count == 0
    detector.detect(frame)
    detector.detect(frame)

    assert detector.call_count == 2
    assert detector.provider_info() == MockDetector().provider_info()
    assert detector.supports_concurrent_inference is False
