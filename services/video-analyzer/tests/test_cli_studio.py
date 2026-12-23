"""``studio-stitch`` and ``studio-crop`` CLI commands with a fake FFmpeg (#277)."""

from __future__ import annotations

import io
import json
import re
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import cv2
import numpy as np
import pytest

from tests.protocol_support import studio_payload
from tests.studio_support import (
    FakeFFmpeg,
    create_request,
    make_clip,
    make_segment,
    make_segment_map,
    parsed_protocol,
    source_file,
    video_probe,
)
from video_analyzer import cli_studio
from video_analyzer.cli import main as cli_main
from video_analyzer.studio.errors import StudioProjectStorageError
from video_analyzer.studio.project_models import StudioProject, StudioProjectPatchRequest
from video_analyzer.studio.project_store import (
    REVIEW_VIDEO_FILENAME,
    ProjectChange,
    StudioProjectStore,
)

PROJECT_ID = UUID("11111111-2222-4333-8444-555555555555")


@pytest.fixture
def ffmpeg(monkeypatch: pytest.MonkeyPatch) -> FakeFFmpeg:
    fake = FakeFFmpeg()
    monkeypatch.setattr(cli_studio.FFmpegClient, "from_settings", lambda _: fake)
    monkeypatch.setattr(cli_studio, "_POLL_INTERVAL_SEC", 0.002)
    return fake


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A folder with a snapshot file and an empty env file; the working folder of the command."""
    snapshot = json.dumps(studio_payload(), ensure_ascii=False)
    (tmp_path / "snapshot.json").write_text(snapshot, encoding="utf-8")
    (tmp_path / "test.env").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def store(workspace: Path) -> StudioProjectStore:
    return StudioProjectStore(workspace / "projects", recover_interrupted=False)


def _run(command: str, *args: str) -> int:
    return cli_main([command, "--projects-dir", "projects", "--env-file", "test.env", *args])


def _stitch(*args: str) -> int:
    return _run("studio-stitch", "--project-id", str(PROJECT_ID), *args)


def _crop(*args: str) -> int:
    return _run("studio-crop", "--project-id", str(PROJECT_ID), *args)


# --------------------------------------------------------------------- studio-stitch


def test_stitch_creates_a_project_and_prints_the_segment_map(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    store: StudioProjectStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("1-період.MOV", "3-період(ч-1).MOV", "3-період(ч-2).MOV"):
        source_file(workspace / "кліпи", name)
    ffmpeg.probes["1-період.MOV"] = video_probe(duration_sec=61.5)
    ffmpeg.measured_durations = {"1-період.MOV": 61.5}
    clips = [
        "--clip=3=кліпи/3-період(ч-1).MOV",
        "--clip=1=кліпи/1-період.MOV",
        "--clip=3=кліпи/3-період(ч-2).MOV",
    ]

    exit_code = _run("studio-stitch", "--snapshot", "snapshot.json", *clips)

    assert exit_code == 0
    lines = capsys.readouterr().out.splitlines()
    (summary,) = store.list_summaries()
    review_video = store.review_video(store.get(summary.project_id))
    start = lines.index(f"projectId: {summary.project_id}")
    assert lines[start + 1] == f"reviewVideoPath: {review_video}"
    assert lines[start + 2] == "Review video: 1920x1080, 30 fps, 1:21.500"
    # The temp folder of the test may contain spaces.
    rows = [re.split(r"\s+", line.strip(), maxsplit=6) for line in lines[start + 5 :]]
    full_frame = "0.000,0.000,1.000,1.000"
    footage = workspace.resolve() / "кліпи"
    assert rows == [
        ["0", "1", "1", "0:00.000", "1:01.500", full_frame, str(footage / "1-період.MOV")],
        ["1", "3", "1", "1:01.500", "1:11.500", full_frame, str(footage / "3-період(ч-1).MOV")],
        ["2", "3", "2", "1:11.500", "1:21.500", full_frame, str(footage / "3-період(ч-2).MOV")],
    ]
    assert "[100%] completed" in lines
    assert review_video is not None


def test_existing_project_is_updated_without_a_new_snapshot(
    ffmpeg: FakeFFmpeg, workspace: Path, store: StudioProjectStore
) -> None:
    for name in ("a.MOV", "b.MOV"):
        source_file(workspace, name)
    protocol = parsed_protocol()
    protocol_file = workspace / "protocol.json"
    protocol_file.write_text(protocol.model_dump_json(by_alias=True), encoding="utf-8")

    assert _stitch("--snapshot", "snapshot.json", "--clip", "1=a.MOV") == 0
    assert _stitch("--clip", "2=b.MOV", "--protocol-json", str(protocol_file)) == 0
    assert _stitch() == 0

    project = store.get(PROJECT_ID)
    assert [Path(clip.local_path).name for clip in project.period_clips] == ["b.MOV"]
    assert project.protocol == protocol
    assert [name for name, _ in ffmpeg.transcodes] == ["a.MOV", "b.MOV", "b.MOV"]


def test_only_the_own_interrupted_stitch_is_recovered(
    ffmpeg: FakeFFmpeg, workspace: Path, store: StudioProjectStore
) -> None:
    clip = make_clip(source_file(workspace, "a.MOV"))
    other_id = uuid4()
    for project_id in (PROJECT_ID, other_id):
        store.create(create_request([clip]), project_id)
        store.update(project_id, lambda project: project.with_stitch(status="processing"))

    assert _stitch() == 0

    assert store.get(PROJECT_ID).stitch_state.status == "completed"
    assert store.get(other_id).stitch_state.status == "processing"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--clip", "1=a.MOV"], "--snapshot or --match-id is required for a new project"),
        (["--snapshot", "missing.json"], "missing.json"),
        (["--snapshot", "snapshot.json"], "no period clips"),
        (["--snapshot", "snapshot.json", "--clip", "1=немає.MOV"], "немає.MOV"),
        (["--snapshot", "snapshot.json", "--protocol-json", "missing.json"], "missing.json"),
        (["--snapshot", "snapshot.json", "--protocol-json", "snapshot.json"], "not a parse"),
    ],
)
def test_unusable_stitch_input_exits_with_2(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str,
) -> None:
    source_file(workspace, "a.MOV")

    assert _stitch(*args) == 2

    assert message in capsys.readouterr().err
    assert ffmpeg.transcodes == []


def test_protocol_of_another_match_is_refused(
    ffmpeg: FakeFFmpeg, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    foreign = parsed_protocol().model_copy(update={"match_id": uuid4()})
    (workspace / "protocol.json").write_text(foreign.model_dump_json(by_alias=True), "utf-8")

    assert _stitch("--snapshot", "snapshot.json", "--protocol-json", "protocol.json") == 2

    assert "does not belong to the match" in capsys.readouterr().err


@pytest.mark.parametrize("clip", ["a.MOV", "0=a.MOV", "first=a.MOV", "1=", "²=a.MOV"])
def test_malformed_clip_argument_is_explained(
    workspace: Path, capsys: pytest.CaptureFixture[str], clip: str
) -> None:
    with pytest.raises(SystemExit) as error:
        _stitch("--clip", clip)

    assert error.value.code == 2
    assert "expected PERIOD=PATH" in capsys.readouterr().err


def test_failed_stitch_exits_with_1(
    ffmpeg: FakeFFmpeg, workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source_file(workspace, "a.MOV")
    ffmpeg.probes["a.MOV"] = RuntimeError("moov atom not found")

    assert _stitch("--snapshot", "snapshot.json", "--clip", "1=a.MOV") == 1

    assert "moov atom not found" in capsys.readouterr().err


def test_stitch_whose_end_cannot_be_saved_exits_with_1(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_file(workspace, "a.MOV")
    real_update = StudioProjectStore.update

    def update(store: StudioProjectStore, project_id: UUID, change: ProjectChange) -> StudioProject:
        if ffmpeg.transcodes:
            raise StudioProjectStorageError("The drive was unplugged.")
        return real_update(store, project_id, change)

    monkeypatch.setattr(StudioProjectStore, "update", update)

    assert _stitch("--snapshot", "snapshot.json", "--clip", "1=a.MOV") == 1

    assert "that could not be saved" in capsys.readouterr().err


def test_ctrl_c_cancels_the_stitch(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    store: StudioProjectStore,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source_file(workspace, "a.MOV")
    transcoding = threading.Event()

    def transcode_until_cancelled(cancel_event: threading.Event) -> None:
        transcoding.set()
        cancel_event.wait(10)

    def press_ctrl_c(_: float) -> None:
        assert transcoding.wait(10)
        raise KeyboardInterrupt

    ffmpeg.before_transcode = transcode_until_cancelled
    monkeypatch.setattr(cli_studio.time, "sleep", press_ctrl_c)

    assert _stitch("--snapshot", "snapshot.json", "--clip", "1=a.MOV") == 1

    assert "stitch cancelled" in capsys.readouterr().err
    assert store.get(PROJECT_ID).stitch_state.status == "cancelled"


# --------------------------------------------------------------------- studio-crop


@pytest.fixture
def stitched(workspace: Path, store: StudioProjectStore) -> StudioProject:
    """A project with a 10-second clip of period 4 that starts at 20 seconds."""
    first = make_clip(source_file(workspace, "1-період.MOV"), 1)
    last = make_clip(source_file(workspace, "4-період.MOV"), 4)
    store.create(create_request([first, last]), PROJECT_ID)
    segment_map = make_segment_map(
        make_segment(first, 0.0, 20.0), make_segment(last, 20.0, 30.0, 1)
    )
    (store.project_dir(PROJECT_ID) / REVIEW_VIDEO_FILENAME).write_bytes(b"review")
    return store.update(
        PROJECT_ID,
        lambda project: project.with_stitch(status="completed", segment_map=segment_map),
    )


def test_crop_is_saved_and_described(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    stitched: StudioProject,
    capsys: pytest.CaptureFixture[str],
) -> None:
    out = workspace / "кадри" / "м'яч.png"

    assert _crop("--time-sec", "22.5", "--box", "0.4,0.4,0.2,0.2", "--out", str(out)) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[:3] == [
        f"Source: {stitched.period_clips[1].local_path} (period 4)",
        "Offset: 2.500 s",
        "Native rect: x=1536, y=864, 768x432 px",
    ]
    assert lines[3].startswith("Image: 768x432 px, image/png, ")
    assert re.fullmatch(r"Elapsed: \d+ ms", lines[4])
    assert lines[5] == f"Written to: {out.resolve()}"
    image = cv2.imdecode(np.frombuffer(out.read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (432, 768, 3)


@pytest.mark.parametrize(
    ("args", "signature", "longest_side"),
    [
        (["--out", "crop.jpg"], b"\xff\xd8", 1024),
        (["--out", "crop.PNG"], b"\x89PNG", 1024),
        (["--out", "crop.png", "--format", "jpeg", "--quality", "60"], b"\xff\xd8", 1024),
        (["--out", "crop.jpg", "--max-output-size", "256"], b"\xff\xd8", 256),
    ],
)
def test_crop_defaults_follow_the_api_and_the_file_name(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    stitched: StudioProject,
    args: list[str],
    signature: bytes,
    longest_side: int,
) -> None:
    assert _crop("--time-sec", "0", *args) == 0

    data = (workspace / args[1]).read_bytes()
    assert data.startswith(signature)
    image = cv2.imdecode(np.frombuffer(data, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert max(image.shape) == longest_side


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--time-sec", "31", "--out", "a.jpg"], "between 0 and 30.000"),
        (["--time-sec", "-1", "--out", "a.jpg"], "invalid --time-sec"),
        (["--time-sec", "0", "--quality", "10", "--out", "a.jpg"], "invalid --quality"),
        (["--time-sec", "0", "--box", "0,0,2,1", "--out", "a.jpg"], "invalid --box"),
        (["--time-sec", "0", "--out", "."], "is a directory"),
        (["--time-sec", "0", "--out", "4-період.MOV"], "must not overwrite a source clip"),
        (
            ["--time-sec", "0", "--out", f"projects/{PROJECT_ID}/{REVIEW_VIDEO_FILENAME}"],
            "must not be inside the project folder",
        ),
    ],
)
def test_unusable_crop_input_exits_with_2_and_changes_nothing(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    store: StudioProjectStore,
    stitched: StudioProject,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str,
) -> None:
    assert _crop(*args) == 2

    assert message in capsys.readouterr().err
    assert ffmpeg.crops == []
    assert (workspace / "4-період.MOV").read_bytes() == b"source footage"
    assert (store.project_dir(PROJECT_ID) / REVIEW_VIDEO_FILENAME).read_bytes() == b"review"


def test_crop_never_overwrites_a_clip_that_is_not_stitched_yet(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    store: StudioProjectStore,
    stitched: StudioProject,
    capsys: pytest.CaptureFixture[str],
) -> None:
    new_clip = source_file(workspace, "2-період.MOV")
    patch = StudioProjectPatchRequest(period_clips=[make_clip(new_clip, 2)])
    store.patch(stitched.project_id, patch)

    # Neither the new clip nor the clips of the old review video.
    for name in ("2-період.MOV", "4-період.MOV"):
        assert _crop("--time-sec", "0", "--out", name) == 2
        assert "must not overwrite a source clip" in capsys.readouterr().err
        assert (workspace / name).read_bytes() == b"source footage"


def test_crop_needs_a_stitched_project(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    store: StudioProjectStore,
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = ["--time-sec", "0", "--out", "a.jpg"]

    assert _crop(*args) == 2
    assert "was not found" in capsys.readouterr().err
    store.create(create_request(), PROJECT_ID)
    assert _crop(*args) == 2
    assert "run studio-stitch first" in capsys.readouterr().err


def test_undecodable_frame_exits_with_1(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    stitched: StudioProject,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ffmpeg.frames = [RuntimeError("corrupt stream")]

    assert _crop("--time-sec", "0", "--out", "a.jpg") == 1

    assert "corrupt stream" in capsys.readouterr().err
    assert not (workspace / "a.jpg").exists()


@pytest.mark.parametrize("box", ["0,0,1", "0,0,1,1,1", "a,b,c,d", ""])
def test_malformed_box_is_explained(
    workspace: Path, capsys: pytest.CaptureFixture[str], box: str
) -> None:
    with pytest.raises(SystemExit) as error:
        _crop("--time-sec", "0", "--out", "a.jpg", "--box", box)

    assert error.value.code == 2
    assert "expected four numbers X,Y,W,H" in capsys.readouterr().err


def test_cyrillic_paths_survive_a_legacy_windows_code_page(
    ffmpeg: FakeFFmpeg,
    workspace: Path,
    stitched: StudioProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw: Any = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))

    exit_code = _crop("--time-sec", "21", "--out", "a.jpg")

    sys.stdout.flush()
    assert exit_code == 0
    assert b"4-??????.MOV (period 4)" in raw.getvalue()
