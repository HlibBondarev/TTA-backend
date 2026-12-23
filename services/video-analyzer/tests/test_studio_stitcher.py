"""Stitching period clips into one review video, with a fake FFmpeg (#277)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.studio_support import HLG, FakeFFmpeg, make_clip, source_file, video_probe
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.studio import stitcher as stitcher_module
from video_analyzer.studio.errors import StudioNoClipsError, StudioSourceMissingError
from video_analyzer.studio.project_models import FULL_FRAME, StudioPeriodClip
from video_analyzer.studio.project_store import REVIEW_VIDEO_FILENAME, STITCH_TMP_DIRNAME
from video_analyzer.studio.stitcher import (
    STAGE_WAITING_FOR_PLAYER,
    StitchResult,
    StudioStitcher,
    plan_review_layouts,
)


@dataclass
class _Stitch:
    """One stitch in a project folder, with everything it reported."""

    folder: Path
    ffmpeg: FakeFFmpeg = field(default_factory=FakeFFmpeg)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    progress: list[tuple[str, int]] = field(default_factory=list)
    probed: list[StudioPeriodClip] = field(default_factory=list)

    @property
    def review_video(self) -> Path:
        return self.folder / REVIEW_VIDEO_FILENAME

    @property
    def temp_dir(self) -> Path:
        return self.folder / STITCH_TMP_DIRNAME

    def run(self, *clips: StudioPeriodClip) -> StitchResult:
        return StudioStitcher(self.ffmpeg).stitch(  # type: ignore[arg-type]
            clips,
            self.folder,
            on_probed=self.probed.extend,
            on_progress=lambda stage, percent: self.progress.append((stage, percent)),
            cancel_event=self.cancel_event,
        )


@pytest.fixture
def stitch(tmp_path: Path) -> _Stitch:
    folder = tmp_path / "project"
    folder.mkdir()
    return _Stitch(folder)


@pytest.fixture
def clips(tmp_path: Path) -> list[StudioPeriodClip]:
    """Period 2 is missing and period 3 has two parts; the names are Cyrillic."""
    footage = tmp_path / "Матчі"
    return [
        make_clip(source_file(footage, "1-період.MOV"), 1),
        make_clip(source_file(footage, "3-період(ч-1).MOV"), 3, 0),
        make_clip(source_file(footage, "3-період(ч-2).MOV"), 3, 1),
    ]


def test_clips_become_one_video_with_a_map_of_measured_durations(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    stitch.ffmpeg.probes["1-період.MOV"] = video_probe(color_transfer=HLG, video_stream_index=2)
    # The encoded segments differ a little from the 10 seconds the sources claim to have.
    stitch.ffmpeg.measured_durations = {
        "1-період.MOV": 9.966667,
        "3-період(ч-1).MOV": 10.033333,
        "3-період(ч-2).MOV": 4.5,
    }

    result = stitch.run(*clips)

    joined = "1-період.MOV;3-період(ч-1).MOV;3-період(ч-2).MOV;"
    assert stitch.review_video.read_text(encoding="utf-8") == joined
    assert os.listdir(stitch.folder) == [REVIEW_VIDEO_FILENAME]
    assert stitch.ffmpeg.joined_durations == [pytest.approx(24.5)]
    segment_map = result.segment_map
    assert segment_map.total_duration_sec == pytest.approx(24.5)
    borders = [(s.stitched_start_sec, s.stitched_end_sec) for s in segment_map.segments]
    assert borders == [(0.0, 9.966667), (9.966667, 20.0), (20.0, 24.5)]
    assert [s.source_path for s in segment_map.segments] == [clip.local_path for clip in clips]
    assert [s.segment_index for s in segment_map.segments] == [0, 1, 2]
    first = segment_map.segments[0]
    assert (first.source_color_transfer, first.source_video_stream_index) == (HLG, 2)
    assert (first.source_width, first.source_height, first.source_fps) == (3840, 2160, 60.0)
    assert result.review_video_probe.codec_name == "hevc"
    assert [clip.probe.color_transfer for clip in stitch.probed if clip.probe] == [HLG, None, None]


def test_concat_list_never_contains_a_source_path(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    stitch.run(*clips)

    assert stitch.ffmpeg.concat_lists == [
        "file 'seg_0000.mp4'\nduration 10.000000\n"
        "file 'seg_0001.mp4'\nduration 10.000000\n"
        "file 'seg_0002.mp4'\nduration 10.000000\n"
    ]


def test_single_clip_needs_no_concatenation(stitch: _Stitch, clips: list[StudioPeriodClip]) -> None:
    stitch.review_video.write_text("older review", encoding="utf-8")

    result = stitch.run(clips[0])

    assert stitch.ffmpeg.concat_lists == []
    assert stitch.review_video.read_text(encoding="utf-8") == "1-період.MOV;"
    assert os.listdir(stitch.folder) == [REVIEW_VIDEO_FILENAME]
    assert len(result.segment_map.segments) == 1


def test_progress_follows_the_length_of_the_clips(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    stitch.ffmpeg.probes["1-період.MOV"] = video_probe(duration_sec=30.0)

    stitch.run(*clips)

    assert stitch.progress == [
        ("probing", 1),
        ("transcoding 1/3", 5),
        ("transcoding 2/3", 56),
        ("transcoding 3/3", 73),
        ("joining", 92),
    ]


# --------------------------------------------------------------------- review format


@pytest.mark.parametrize(
    ("source_fps", "review_fps"),
    [(60.0, 30.0), (59.94, 30.0), (30000 / 1001, 29.97), (25.0, 25.0), (24000 / 1001, 23.976)],
)
def test_frame_rate_is_capped_and_low_rates_are_kept(source_fps: float, review_fps: float) -> None:
    (layout,) = plan_review_layouts([video_probe(fps=source_fps)])

    assert layout.fps == pytest.approx(review_fps)


def test_first_clip_defines_the_canvas_and_any_sound_is_kept() -> None:
    probes = [
        video_probe(has_audio=False),
        video_probe(width=1440, height=1080, fps=25.0),
        video_probe(width=1280, height=720, has_audio=False),
    ]

    layouts = plan_review_layouts(probes)

    assert {(layout.canvas_width, layout.canvas_height) for layout in layouts} == {(1920, 1080)}
    assert {(layout.fps, layout.has_audio) for layout in layouts} == {(30.0, True)}
    assert [layout.content_rect for layout in layouts] == [
        (0, 0, 1920, 1080),
        (240, 0, 1440, 1080),
        (0, 0, 1920, 1080),
    ]
    assert [layout.fills_canvas for layout in layouts] == [True, False, True]


def test_match_without_sound_stays_without_sound() -> None:
    layouts = plan_review_layouts([video_probe(has_audio=False), video_probe(has_audio=False)])

    assert not any(layout.has_audio for layout in layouts)


def test_segment_map_tells_where_a_clip_lies_between_black_bars(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    stitch.ffmpeg.probes["3-період(ч-1).MOV"] = video_probe(width=1440, height=1080)

    segments = stitch.run(*clips).segment_map.segments

    assert [segment.content_box_normalized for segment in segments] == [
        FULL_FRAME,
        (0.125, 0.0, 0.875, 1.0),
        FULL_FRAME,
    ]


# --------------------------------------------------------------------- failures


def test_nothing_is_written_without_clips_or_source_files(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    Path(clips[1].local_path).unlink()

    with pytest.raises(StudioNoClipsError):
        stitch.run()
    with pytest.raises(StudioSourceMissingError, match=r"3-період\(ч-1\)\.MOV"):
        stitch.run(*clips)

    assert os.listdir(stitch.folder) == []


def _fail_to_transcode(stitch: _Stitch) -> type[Exception]:
    def fail(_: threading.Event) -> None:
        raise RuntimeError("all encoders failed")

    stitch.ffmpeg.before_transcode = fail
    return RuntimeError


def _cancel_the_transcode(stitch: _Stitch) -> type[Exception]:
    stitch.ffmpeg.before_transcode = threading.Event.set
    return FFmpegCancelledError


def _produce_an_unreadable_video(stitch: _Stitch) -> type[Exception]:
    stitch.ffmpeg.probes["joined.mp4"] = RuntimeError("no video stream")
    return RuntimeError


@pytest.mark.parametrize(
    "break_stitch", [_fail_to_transcode, _cancel_the_transcode, _produce_an_unreadable_video]
)
def test_unfinished_stitch_keeps_the_old_review_video(
    stitch: _Stitch,
    clips: list[StudioPeriodClip],
    break_stitch: Callable[[_Stitch], type[Exception]],
) -> None:
    stitch.review_video.write_text("older review", encoding="utf-8")
    expected_error = break_stitch(stitch)

    with pytest.raises(expected_error):
        stitch.run(*clips)

    assert stitch.review_video.read_text(encoding="utf-8") == "older review"
    assert os.listdir(stitch.folder) == [REVIEW_VIDEO_FILENAME]


def test_leftovers_of_a_crashed_stitch_are_removed_first(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    stitch.temp_dir.mkdir()
    (stitch.temp_dir / "seg_0009.mp4").write_bytes(b"old")

    stitch.run(*clips)

    assert not stitch.temp_dir.exists()


# --------------------------------------------------------------------- video in use (Windows)


def _lock_review_video(monkeypatch: pytest.MonkeyPatch, blocked_attempts: int) -> None:
    """Behave like Windows while a player reads the old review video."""
    real_replace, attempts = os.replace, []

    def replace(source: Path, destination: Path) -> None:
        attempts.append(destination)
        if len(attempts) <= blocked_attempts:
            raise PermissionError(32, "The process cannot access the file")
        real_replace(source, destination)

    monkeypatch.setattr(stitcher_module.os, "replace", replace)
    monkeypatch.setattr(stitcher_module, "_PUBLISH_RETRY_SEC", 0.001)


def test_new_video_waits_until_the_player_closes_the_old_one(
    stitch: _Stitch, clips: list[StudioPeriodClip], monkeypatch: pytest.MonkeyPatch
) -> None:
    stitch.review_video.write_text("older review", encoding="utf-8")
    _lock_review_video(monkeypatch, blocked_attempts=4)

    stitch.run(clips[0])

    assert stitch.review_video.read_text(encoding="utf-8") == "1-період.MOV;"
    assert [stage for stage, _ in stitch.progress].count(STAGE_WAITING_FOR_PLAYER) == 1


def test_waiting_for_the_player_can_be_cancelled(
    stitch: _Stitch, clips: list[StudioPeriodClip], monkeypatch: pytest.MonkeyPatch
) -> None:
    stitch.review_video.write_text("older review", encoding="utf-8")
    _lock_review_video(monkeypatch, blocked_attempts=1_000_000)
    timer = threading.Timer(0.05, stitch.cancel_event.set)
    timer.start()

    with pytest.raises(FFmpegCancelledError, match="in use"):
        stitch.run(clips[0])

    assert stitch.review_video.read_text(encoding="utf-8") == "older review"
    assert not stitch.temp_dir.exists()


def test_missing_write_permission_is_not_mistaken_for_a_player(
    stitch: _Stitch, clips: list[StudioPeriodClip], monkeypatch: pytest.MonkeyPatch
) -> None:
    _lock_review_video(monkeypatch, blocked_attempts=1_000_000)

    with pytest.raises(PermissionError):
        stitch.run(clips[0])
