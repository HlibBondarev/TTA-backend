"""Stitching period clips into one review video, with a fake FFmpeg (#277)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from tests.studio_support import HLG, FakeFFmpeg, make_clip, source_file, video_probe
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError
from video_analyzer.studio.errors import StudioNoClipsError, StudioSourceMissingError
from video_analyzer.studio.project_models import FULL_FRAME, StudioPeriodClip
from video_analyzer.studio.stitcher import StitchResult, StudioStitcher, plan_review_layouts


@dataclass
class _Stitch:
    """One stitch with everything it reported."""

    temp_dir: Path
    ffmpeg: FakeFFmpeg = field(default_factory=FakeFFmpeg)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    progress: list[tuple[str, int]] = field(default_factory=list)
    probed: list[StudioPeriodClip] = field(default_factory=list)
    video: str | None = None

    def run(self, *clips: StudioPeriodClip) -> StitchResult:
        with StudioStitcher(self.ffmpeg).stitch(  # type: ignore[arg-type]
            clips,
            self.temp_dir,
            on_probed=self.probed.extend,
            on_progress=lambda stage, percent: self.progress.append((stage, percent)),
            cancel_event=self.cancel_event,
        ) as result:
            self.video = result.video.read_text(encoding="utf-8")
        return result


@pytest.fixture
def stitch(tmp_path: Path) -> _Stitch:
    return _Stitch(tmp_path / "temp")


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

    assert stitch.video == "1-період.MOV;3-період(ч-1).MOV;3-період(ч-2).MOV;"
    assert not stitch.temp_dir.exists()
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
    result = stitch.run(clips[0])

    assert stitch.ffmpeg.concat_lists == []
    assert stitch.video == "1-період.MOV;"
    assert not stitch.temp_dir.exists()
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

    assert not stitch.temp_dir.exists()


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
def test_unfinished_stitch_yields_no_video_and_cleans_up(
    stitch: _Stitch,
    clips: list[StudioPeriodClip],
    break_stitch: Callable[[_Stitch], type[Exception]],
) -> None:
    expected_error = break_stitch(stitch)

    with pytest.raises(expected_error):
        stitch.run(*clips)

    assert stitch.video is None
    assert not stitch.temp_dir.exists()


def test_leftovers_of_a_crashed_stitch_are_removed_first(
    stitch: _Stitch, clips: list[StudioPeriodClip]
) -> None:
    leftover = stitch.temp_dir / "seg_0009.mp4"
    stitch.temp_dir.mkdir()
    leftover.write_bytes(b"old")
    found: list[bool] = []
    stitch.ffmpeg.before_transcode = lambda _: found.append(leftover.exists())

    stitch.run(clips[0])

    assert found == [False]
    assert not stitch.temp_dir.exists()
