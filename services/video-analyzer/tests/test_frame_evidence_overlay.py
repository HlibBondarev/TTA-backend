"""Frame-evidence overlay renderer (#206) and the ``render-frame-evidence`` command."""

from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from tests.test_actor_refinement_replay import make_records
from tests.test_refined_matching import (
    EVENT_TIME,
    FRAME_H,
    FRAME_W,
    NEIGHBOUR_ID,
    SHOOTER_ID,
    _evidence,
)
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.frame_evidence_overlay import (
    OverlayError,
    _with_frame_time,
    check_output_dir,
    draw_overlay,
    frame_content,
    overlay_times,
    render_frame_evidence,
)
from video_analyzer.pass2.refined_matching import (
    DEFAULT_SEARCH_WINDOW,
    TIME_SOURCE_BALL_RELEASE,
    BoxSample,
    CandidateSample,
    SceneEvidence,
    TimeRefinement,
)
from video_analyzer.pass2.scene_filter import RejectReason

RELEASE = EVENT_TIME + 0.5


def _debug_dir(tmp_path: Path) -> Path:
    debug_dir = tmp_path / "rerun_debug"
    debug_dir.mkdir()
    for index, record in make_records().items():
        record["eventName"] = "Shot on Goal"
        (debug_dir / f"event_{index:03d}_pass2.json").write_text(json.dumps(record), "utf-8")
    return debug_dir


def _anchored_evidence():  # noqa: ANN202
    base = _evidence()
    anchor = TimeRefinement(EVENT_TIME, RELEASE, TIME_SOURCE_BALL_RELEASE, DEFAULT_SEARCH_WINDOW)
    return base.__class__(
        hint=base.hint,
        frame_width=base.frame_width,
        frame_height=base.frame_height,
        tracks=base.tracks,
        ball=base.ball,
        anchor=anchor,
    )


# ----------------------------------------------------------------------------- content


def test_overlay_times_add_the_anchored_time_only_when_it_moved() -> None:
    assert overlay_times(_evidence()) == [("pass1", EVENT_TIME)]
    assert overlay_times(_anchored_evidence()) == [("pass1", EVENT_TIME), ("anchored", RELEASE)]


def test_frame_content_selects_every_box_of_the_nearest_frame() -> None:
    evidence = _evidence()

    content = frame_content(evidence, EVENT_TIME)

    assert {track.track_id for track, _ in content.tracks} == {SHOOTER_ID, NEIGHBOUR_ID}
    assert {sample.frame_index for _, sample in content.tracks} == {
        content.tracks[0][1].frame_index
    }
    assert all(c.sample.frame_index == content.tracks[0][1].frame_index for c in content.balls)


def test_frame_content_is_empty_without_samples() -> None:
    empty = _evidence(tracks=(), ball=())

    content = frame_content(empty, EVENT_TIME)

    assert (content.tracks, content.balls, content.excluded) == ((), (), ())


def test_frame_content_keeps_rejected_balls_and_excluded_players() -> None:
    evidence = _evidence()
    frame = evidence.tracks[0].samples[0]
    near = BoxSample(frame.frame_index, frame.video_time_sec, (1.0, 1.0, 9.0, 9.0), 0.4)
    scene = SceneEvidence(
        ball_candidates=(CandidateSample(near, RejectReason.WORLD_STATIC),),
        excluded_players=(CandidateSample(near, RejectReason.OUTSIDE_WATER),),
    )
    with_scene = evidence.__class__(
        hint=evidence.hint,
        frame_width=evidence.frame_width,
        frame_height=evidence.frame_height,
        tracks=evidence.tracks,
        ball=evidence.ball,
        scene=scene,
    )

    content = frame_content(with_scene, frame.video_time_sec)

    assert [c.reject_reason for c in content.balls] == [RejectReason.WORLD_STATIC]
    assert [c.reject_reason for c in content.excluded] == [RejectReason.OUTSIDE_WATER]


# ----------------------------------------------------------------------------- rendering


def test_render_writes_one_image_per_field_event_and_skips_the_rest(tmp_path: Path) -> None:
    debug_dir = _debug_dir(tmp_path)
    out_dir = tmp_path / "overlays"

    report = render_frame_evidence(debug_dir, out_dir)

    assert sorted(path.name for path in report.written) == [
        "event_001_pass1.png",
        "event_002_pass1.png",
    ]
    assert set(report.skipped) == {3, 4, 6}
    image = cv2.imread(str(out_dir / "event_001_pass1.png"))
    assert image.shape == (FRAME_H, FRAME_W, 3)


def test_render_draws_the_boxes_on_the_frame_source_image(tmp_path: Path) -> None:
    debug_dir = _debug_dir(tmp_path)
    requested: list[tuple[float, int, int]] = []

    def source(time_sec: float, width: int, height: int) -> np.ndarray:
        requested.append((time_sec, width, height))
        return np.zeros((height, width, 3), dtype=np.uint8)

    report = render_frame_evidence(debug_dir, tmp_path / "out", source, events={1})

    assert [path.name for path in report.written] == ["event_001_pass1.png"]
    assert requested == [(EVENT_TIME, FRAME_W, FRAME_H)]
    image = cv2.imread(str(report.written[0]))
    assert image.any()  # boxes and the header were drawn on the black frame


def test_render_uses_the_selected_evidence_frame_time_for_the_background(
    tmp_path: Path,
) -> None:
    requested_time = EVENT_TIME + 10.0
    selected = frame_content(_evidence(), requested_time).video_time_sec
    assert selected is not None
    assert selected != requested_time
    seen: list[float] = []

    def source(time_sec: float, width: int, height: int) -> np.ndarray:
        seen.append(time_sec)
        return np.zeros((height, width, 3), dtype=np.uint8)

    draw_overlay(_evidence(), requested_time, source, "header")

    assert seen == [selected]


@pytest.mark.parametrize(("frame_sec", "shown"), [(20.0, False), (20.04, True), (19.75, True)])
def test_header_names_the_box_time_whenever_it_differs_from_the_requested_time(
    frame_sec: float, shown: bool
) -> None:
    header = _with_frame_time("e01", 20.0, frame_sec)

    assert (f"boxes of {frame_sec:.2f}s" in header) is shown


def test_render_reports_an_unreadable_record_as_an_overlay_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_dir = _debug_dir(tmp_path)

    def denied(*_args: object, **_kwargs: object) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", denied)

    with pytest.raises(OverlayError, match="denied"):
        render_frame_evidence(debug_dir, tmp_path / "out")


def test_render_writes_a_second_image_at_the_anchored_time(tmp_path: Path) -> None:
    debug_dir = tmp_path / "rerun_debug"
    debug_dir.mkdir()
    record = {"eventIndex": 1, "eventName": "Shot", "frameEvidence": _anchored_evidence().to_dict()}
    (debug_dir / "event_001_pass2.json").write_text(json.dumps(record), "utf-8")

    report = render_frame_evidence(debug_dir, tmp_path / "out")

    assert [path.name for path in report.written] == [
        "event_001_pass1.png",
        "event_001_anchored.png",
    ]


def test_render_never_writes_into_the_debug_dir(tmp_path: Path) -> None:
    debug_dir = _debug_dir(tmp_path)
    before = {p: p.read_bytes() for p in debug_dir.iterdir()}

    with pytest.raises(OverlayError, match="outside the rerun debug directory"):
        render_frame_evidence(debug_dir, debug_dir / "overlays")
    with pytest.raises(OverlayError):
        render_frame_evidence(debug_dir, debug_dir)

    assert {p: p.read_bytes() for p in debug_dir.iterdir()} == before


def test_check_output_dir_allows_a_sibling_directory(tmp_path: Path) -> None:
    assert check_output_dir(tmp_path / "debug", tmp_path / "overlays") is None


def test_render_reports_an_unreadable_debug_dir(tmp_path: Path) -> None:
    with pytest.raises(OverlayError, match="debug directory not found"):
        render_frame_evidence(tmp_path / "absent", tmp_path / "out")


# ----------------------------------------------------------------------------- CLI


def test_cli_renders_a_blank_canvas_without_a_video(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir = _debug_dir(tmp_path)
    out_dir = tmp_path / "overlays"

    status = cli_main(
        ["render-frame-evidence", "--debug-dir", str(debug_dir), "--out-dir", str(out_dir)]
    )

    assert status == 0
    assert "Wrote 2 overlay image(s)" in capsys.readouterr().out
    assert (out_dir / "event_002_pass1.png").is_file()


def test_cli_filters_events_and_rejects_bad_arguments(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    debug_dir = _debug_dir(tmp_path)
    base = ["render-frame-evidence", "--debug-dir", str(debug_dir)]

    assert cli_main([*base, "--out-dir", str(tmp_path / "one"), "--events", "2"]) == 0
    assert [p.name for p in (tmp_path / "one").iterdir()] == ["event_002_pass1.png"]
    assert cli_main([*base, "--out-dir", str(debug_dir / "x")]) == 2
    assert cli_main([*base, "--out-dir", str(tmp_path / "o"), "--video", "missing.mp4"]) == 2
    assert "video file not found" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli_main([*base, "--out-dir", str(tmp_path / "o"), "--events", "0"])
    with pytest.raises(SystemExit):
        cli_main([*base, "--out-dir", str(tmp_path / "o"), "--events", "a,b"])


def test_cli_draws_on_video_frames_through_the_ffmpeg_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    debug_dir = _debug_dir(tmp_path)
    video = tmp_path / "match.mp4"
    video.write_bytes(b"x")
    calls: list[tuple[Path, float, int, int]] = []

    def fake_extract(self, video_path, time_sec, frame_width, frame_height, **kwargs):  # noqa: ANN001
        calls.append((video_path, time_sec, frame_width, frame_height))
        return np.zeros((frame_height, frame_width, 3), dtype=np.uint8)

    monkeypatch.setattr("video_analyzer.cli_pass2.FFmpegClient.extract_frame_at", fake_extract)

    status = cli_main(
        [
            "render-frame-evidence",
            "--debug-dir",
            str(debug_dir),
            "--out-dir",
            str(tmp_path / "overlays"),
            "--video",
            str(video),
            "--events",
            "1",
        ]
    )

    assert status == 0
    assert calls == [(video.resolve(), EVENT_TIME, FRAME_W, FRAME_H)]
