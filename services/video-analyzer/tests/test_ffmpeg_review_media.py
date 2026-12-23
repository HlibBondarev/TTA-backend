"""FFmpeg commands of the Match Studio review video and of native crops (#277)."""

from __future__ import annotations

import io
import json
import logging
import subprocess
import threading
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from tests.studio_support import HLG, video_probe
from video_analyzer.config import Settings
from video_analyzer.media import ffmpeg_client
from video_analyzer.media.ffmpeg_client import (
    HDR_TO_SDR_FILTER,
    FFmpegCancelledError,
    FFmpegClient,
    ReviewSegmentLayout,
)

SOURCE = Path("D:/Матчі/3-період(ч-1).MOV")
SEGMENT = Path("_stitch_tmp/seg_0000.mp4")
FULL_HD = ReviewSegmentLayout(1920, 1080, 30.0, (0, 0, 1920, 1080), has_audio=True)
PILLARBOX = ReviewSegmentLayout(1920, 1080, 25.0, (240, 0, 1440, 1080), has_audio=True)
# Excerpts of real `ffmpeg -filters` listings; FFmpeg 8 dropped one of the three flags.
FILTERS = """Filters:
  T.. = Timeline support
  | = Source or sink filter
 .S. tonemap           V->V       Conversion to/from different dynamic ranges.
 .SC zscale            V->V       Apply resizing, colorspace and bit depth conversion.
 ... anullsrc          |->A       Null audio source, return empty audio frames.
"""
NEW_FILTERS = """Filters:
 .S tonemap           V->V       Conversion to/from different dynamic ranges.
 .S zscale            V->V       Apply resizing, colorspace and bit depth conversion.
"""
MINIMAL_FILTERS = """Filters:
 ... scale             V->V       Scale the input video size, like zscale does.
 .S. tonemap           V->V       Conversion to/from different dynamic ranges.
 ... tonemap_opencl    V->V       Perform HDR to SDR conversion with tonemapping.
"""
TOOLS = ("zscale", "tonemap")


class _Commands:
    """Records FFmpeg commands; listings, encoder failures and other errors are configurable."""

    def __init__(self, filters: str | Exception = FILTERS, stdout: str = "") -> None:
        self.filters = filters
        self.stdout = stdout
        self.failing_encoders: tuple[str, ...] = ()
        self.calls: list[tuple[str, list[str], dict[str, Any]]] = []

    def __call__(
        self, cmd: list[str], stage_name: str, **options: Any
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((stage_name, cmd, options))
        if "-filters" in cmd:
            if isinstance(self.filters, Exception):
                raise self.filters
            return subprocess.CompletedProcess(cmd, 0, stdout=self.filters, stderr="")
        if "-c:v" in cmd and _option(cmd, "-c:v") in self.failing_encoders:
            raise RuntimeError(f"{stage_name} failed")
        return subprocess.CompletedProcess(cmd, 0, stdout=self.stdout, stderr="")

    def of_stage(self, stage_name: str) -> list[list[str]]:
        return [cmd for stage, cmd, _ in self.calls if stage == stage_name]


def _option(cmd: list[str], name: str) -> str:
    return cmd[cmd.index(name) + 1]


def _client(
    monkeypatch: pytest.MonkeyPatch, commands: _Commands, encoder: str = "libx264", **options: Any
) -> FFmpegClient:
    client = FFmpegClient(video_encoder=encoder, **options)
    monkeypatch.setattr(client, "_run_command", commands)
    return client


def _segment_command(
    monkeypatch: pytest.MonkeyPatch,
    layout: ReviewSegmentLayout = FULL_HD,
    *,
    filters: str | Exception = FILTERS,
    encoder: str = "libx264",
    **probe: Any,
) -> list[str]:
    """Return the command that transcodes a clip with the given properties."""
    commands = _Commands(filters)
    client = _client(monkeypatch, commands, encoder)
    client.transcode_review_segment(SOURCE, video_probe(**probe), SEGMENT, layout)
    (command,) = commands.of_stage("ffmpeg review segment")
    return command


# --------------------------------------------------------------------- settings and probe


def test_client_takes_every_option_from_the_settings() -> None:
    settings = Settings(
        _env_file=None,
        ffmpeg_bin="C:/tools/ffmpeg.exe",
        ffprobe_bin="C:/tools/ffprobe.exe",
        ffmpeg_hwaccel="none",
        ffmpeg_video_encoder="h264_qsv",
        ffmpeg_extraction_threads=3,
        ffmpeg_extraction_hwaccel="d3d11va",
        studio_review_max_bitrate_mbps=12,
    )

    client = FFmpegClient.from_settings(settings)

    expected = FFmpegClient(
        ffmpeg_bin="C:/tools/ffmpeg.exe",
        ffprobe_bin="C:/tools/ffprobe.exe",
        hwaccel="none",
        video_encoder="h264_qsv",
        extraction_threads=3,
        extraction_hwaccel="d3d11va",
        review_max_bitrate_mbps=12,
    )
    ignored = {"_encoder_lock", "_filter_lock"}
    values, expected_values = (
        {name: value for name, value in vars(item).items() if name not in ignored}
        for item in (client, expected)
    )
    assert values == expected_values


@pytest.mark.parametrize(
    ("stream", "color_transfer", "video_duration"),
    [
        ({"color_transfer": HLG, "duration": "5.015"}, HLG, 5.015),
        ({"color_transfer": "bt709", "duration": "N/A"}, "bt709", None),
        ({}, None, None),
    ],
)
def test_probe_reports_color_transfer_and_length_of_the_video_stream(
    monkeypatch: pytest.MonkeyPatch,
    stream: dict[str, str],
    color_transfer: str | None,
    video_duration: float | None,
) -> None:
    video = {"index": 0, "codec_type": "video", "width": 3840, "height": 2160} | stream
    payload = json.dumps({"streams": [video], "format": {"duration": "60.0"}})

    probe = _client(monkeypatch, _Commands(stdout=payload)).probe(SOURCE)

    assert probe.duration_sec == 60.0
    assert (probe.color_transfer, probe.video_duration_sec) == (color_transfer, video_duration)


@pytest.mark.parametrize("stdout", ["", "N/A\n", "0.000000\n"])
def test_unknown_segment_duration_is_an_error(monkeypatch: pytest.MonkeyPatch, stdout: str) -> None:
    known = _client(monkeypatch, _Commands(stdout="9.966667\n"))
    unknown = _client(monkeypatch, _Commands(stdout=stdout))

    assert known.probe_video_duration(SEGMENT) == pytest.approx(9.966667)
    with pytest.raises(RuntimeError, match="no positive video duration"):
        unknown.probe_video_duration(SEGMENT)


# --------------------------------------------------------------------- tone mapping support


@pytest.mark.parametrize(
    ("listing", "is_supported"),
    [(FILTERS, True), (NEW_FILTERS, True), (MINIMAL_FILTERS, False), ("", False)],
)
def test_tone_mapping_needs_both_filters_and_is_checked_once(
    monkeypatch: pytest.MonkeyPatch, listing: str, is_supported: bool
) -> None:
    commands = _Commands(listing)
    client = _client(monkeypatch, commands)

    assert client.supports_hdr_tone_mapping() is is_supported
    assert client.supports_hdr_tone_mapping() is is_supported
    assert len(commands.calls) == 1


@pytest.mark.parametrize("error", [RuntimeError("no such option"), TimeoutError("too slow")])
def test_failed_filter_check_disables_tone_mapping(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: Exception
) -> None:
    with caplog.at_level(logging.WARNING):
        assert not _client(monkeypatch, _Commands(error)).supports_hdr_tone_mapping()

    assert "HDR video is not tone-mapped" in caplog.text


def test_cancelled_filter_check_is_repeated_next_time(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = _Commands(FFmpegCancelledError("cancelled"))
    client = _client(monkeypatch, commands)

    with pytest.raises(FFmpegCancelledError):
        client.supports_hdr_tone_mapping()
    commands.filters = FILTERS

    assert client.supports_hdr_tone_mapping()


# --------------------------------------------------------------------- review segments


@pytest.mark.parametrize("transfer", [HLG, "smpte2084"])
def test_hdr_clip_is_tone_mapped_after_frame_rate_and_scaling(
    monkeypatch: pytest.MonkeyPatch, transfer: str
) -> None:
    command = _segment_command(monkeypatch, color_transfer=transfer)

    assert _option(command, "-vf") == (
        "fps=30.0:start_time=0,scale=1920:1080,"
        "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=hable:desat=0,"
        "zscale=t=bt709:m=bt709:r=tv,format=yuv420p,setsar=1,"
        "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
    )


@pytest.mark.parametrize("filters", [MINIMAL_FILTERS, RuntimeError("no listing")])
def test_hdr_clip_is_converted_without_tone_mapping_on_a_minimal_ffmpeg(
    monkeypatch: pytest.MonkeyPatch, filters: str | Exception
) -> None:
    video_filters = _option(
        _segment_command(monkeypatch, filters=filters, color_transfer=HLG), "-vf"
    )

    assert not any(tool in video_filters for tool in TOOLS)
    assert "format=yuv420p" in video_filters


@pytest.mark.parametrize("transfer", [None, "bt709", "smpte170m"])
def test_sdr_clip_is_not_tone_mapped_and_needs_no_filter_check(
    monkeypatch: pytest.MonkeyPatch, transfer: str | None
) -> None:
    commands = _Commands()
    client = _client(monkeypatch, commands)

    client.transcode_review_segment(SOURCE, video_probe(color_transfer=transfer), SEGMENT, FULL_HD)

    ((_, command, _),) = commands.calls
    assert _option(command, "-vf") == (
        "fps=30.0:start_time=0,scale=1920:1080:out_color_matrix=bt709:out_range=tv,"
        "format=yuv420p,setsar=1,"
        "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
    )


@pytest.mark.parametrize("transfer", [None, HLG])
def test_other_shapes_get_black_bars_after_the_color_conversion(
    monkeypatch: pytest.MonkeyPatch, transfer: str | None
) -> None:
    command = _segment_command(monkeypatch, PILLARBOX, color_transfer=transfer)
    video_filters = _option(command, "-vf")

    assert video_filters.startswith("fps=25.0:start_time=0,scale=1440:1080")
    assert "format=yuv420p,pad=1920:1080:240:0:black,setsar=1," in video_filters


def test_segment_is_seekable_sdr_h264_without_source_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = _segment_command(monkeypatch)
    text = " ".join(command)

    assert _option(command, "-i") == str(SOURCE)
    assert command[-1] == str(SEGMENT)
    assert "-map 0:0 -map 0:a:0" in text
    assert "-c:v libx264 -preset veryfast -crf 23 -maxrate 8M -bufsize 16M" in text
    assert "-pix_fmt yuv420p -g 60" in text
    assert "-force_key_frames expr:gte(t,n_forced*2)" in text
    assert "-colorspace bt709 -color_primaries bt709 -color_trc bt709" in text
    assert "-map_metadata -1 -map_chapters -1 -movflags +faststart" in text


def test_audio_of_a_clip_is_bounded_by_its_video(monkeypatch: pytest.MonkeyPatch) -> None:
    command = _segment_command(monkeypatch, duration_sec=60.0, video_duration_sec=5.0)

    assert _option(command, "-af") == (
        "aresample=async=1:first_pts=0,atrim=end=6.000,apad=whole_dur=6.000"
    )
    assert "-c:a aac -ac 1 -ar 48000 -b:a 96k -shortest" in " ".join(command)


def test_silent_clip_gets_a_silent_track_when_other_clips_have_sound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = _segment_command(monkeypatch, has_audio=False)
    text = " ".join(command)

    assert "-f lavfi -t 11.000 -i anullsrc=channel_layout=mono:sample_rate=48000" in text
    assert "-map 0:0 -map 1:a:0" in text
    assert "-c:a aac -ac 1 -ar 48000 -b:a 96k -shortest" in text
    assert "-af" not in command


def test_match_without_any_sound_gets_no_audio_track(monkeypatch: pytest.MonkeyPatch) -> None:
    silent = ReviewSegmentLayout(1920, 1080, 30.0, (0, 0, 1920, 1080), has_audio=False)
    command = _segment_command(monkeypatch, silent, has_audio=False)

    assert "-an" in command
    assert not {"-af", "-c:a", "-shortest", "lavfi"} & set(command)


@pytest.mark.parametrize(
    ("encoder", "rate_control"),
    [
        ("libx264", "-preset veryfast -crf 23 -maxrate 8M -bufsize 16M"),
        ("h264_nvenc", "-preset p4 -rc vbr -cq 23 -b:v 6M -maxrate 8M -bufsize 16M"),
        ("h264_qsv", "-preset veryfast -b:v 6M -maxrate 8M -bufsize 12M"),
        ("h264_amf", "-quality speed -rc vbr_peak -b:v 6M -maxrate 8M -bufsize 12M"),
    ],
)
def test_every_encoder_keeps_the_review_video_below_the_bitrate_ceiling(
    monkeypatch: pytest.MonkeyPatch, encoder: str, rate_control: str
) -> None:
    text = " ".join(_segment_command(monkeypatch, encoder=encoder))

    assert f"-c:v {encoder} {rate_control} -pix_fmt yuv420p" in text


@pytest.mark.parametrize(
    ("max_mbps", "hardware", "software"),
    [
        (2, "-b:v 2M -maxrate 2M -bufsize 3M", "-maxrate 2M -bufsize 4M"),
        (3, "-b:v 2M -maxrate 3M -bufsize 4M", "-maxrate 3M -bufsize 6M"),
        (25, "-b:v 19M -maxrate 25M -bufsize 38M", "-maxrate 25M -bufsize 50M"),
    ],
)
def test_bitrate_ceiling_is_configurable(
    monkeypatch: pytest.MonkeyPatch, max_mbps: int, hardware: str, software: str
) -> None:
    for encoder, expected in (("h264_qsv", hardware), ("libx264", software)):
        commands = _Commands()
        client = _client(monkeypatch, commands, encoder, review_max_bitrate_mbps=max_mbps)
        client.transcode_review_segment(SOURCE, video_probe(), SEGMENT, FULL_HD)
        (command,) = commands.of_stage("ffmpeg review segment")
        assert f"{expected} -pix_fmt yuv420p" in " ".join(command)


@pytest.mark.parametrize(
    ("encoder", "quality"),
    [
        ("libx264", "-preset veryfast -crf 28"),
        ("h264_nvenc", "-preset p4 -rc vbr -cq 28 -b:v 0"),
        ("h264_qsv", "-preset veryfast -global_quality 28"),
        ("h264_amf", "-quality speed -rc cqp -qp_i 28 -qp_p 28"),
    ],
)
def test_ceiling_does_not_change_the_pass1_mezzanine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, encoder: str, quality: str
) -> None:
    commands = _Commands()
    client = _client(monkeypatch, commands, encoder, review_max_bitrate_mbps=2)

    client.create_pass1_chunks(SOURCE, video_probe(), tmp_path)

    commands_text = [" ".join(cmd) for _, cmd, _ in commands.calls if "-c:v" in cmd]
    assert any(f"-c:v {encoder} {quality} -pix_fmt yuv420p" in text for text in commands_text)
    assert not any("-maxrate" in text for text in commands_text)


def test_broken_hardware_encoders_are_skipped_for_later_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = _Commands(stdout=" V....D h264_nvenc\n V....D h264_qsv\n V....D libx264\n")
    commands.failing_encoders = ("h264_nvenc", "h264_qsv")
    client = _client(monkeypatch, commands, "auto")

    used = [
        client.transcode_review_segment(SOURCE, video_probe(), SEGMENT, FULL_HD) for _ in range(2)
    ]

    assert used == ["libx264", "libx264"]
    tried = [_option(cmd, "-c:v") for cmd in commands.of_stage("ffmpeg review segment")]
    assert tried == ["h264_nvenc", "h264_qsv", "libx264", "libx264"]


def test_time_limit_grows_with_the_video_and_cancellation_is_passed_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    commands = _Commands()
    client = _client(monkeypatch, commands, ffmpeg_timeout_sec=100.0)
    cancel_event = threading.Event()

    client.transcode_review_segment(
        SOURCE, video_probe(duration_sec=600.0), SEGMENT, FULL_HD, cancel_event
    )
    client.concat_review_segments(Path("list.txt"), Path("joined.mp4"), 3000.0, cancel_event)

    assert [options["timeout_sec"] for _, _, options in commands.calls] == [6100.0, 30100.0]
    assert all(options["cancel_event"] is cancel_event for _, _, options in commands.calls)


def test_segments_are_joined_without_reencoding(monkeypatch: pytest.MonkeyPatch) -> None:
    commands = _Commands()
    list_path, joined = Path("_stitch_tmp/concat_list.txt"), Path("_stitch_tmp/joined.mp4")
    client = _client(monkeypatch, commands)

    assert client.concat_review_segments(list_path, joined, duration_sec=20.0) == joined

    (command,) = commands.of_stage("ffmpeg review concat")
    text = " ".join(command)
    assert f"-copyts -f concat -safe 0 -i {list_path} -c copy -movflags +faststart" in text
    assert command[-1] == str(joined)


# --------------------------------------------------------------------- native crops


class _DecoderProcess:
    """Stands for an FFmpeg process that writes raw video to its standard output."""

    def __init__(self, output: bytes, returncode: int = 0, stderr: bytes = b"") -> None:
        self.stdout = io.BytesIO(output)
        self.stderr = io.BytesIO(stderr)
        self.returncode = returncode

    def poll(self) -> int:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def terminate(self) -> None:
        """Nothing runs, so there is nothing to stop."""

    def kill(self) -> None:
        """Nothing runs, so there is nothing to stop."""


def _decode(monkeypatch: pytest.MonkeyPatch, process: _DecoderProcess) -> list[list[str]]:
    """Let every decoder call return ``process``; return the list that receives the commands."""
    commands: list[list[str]] = []

    def popen(cmd: list[str], **_: Any) -> _DecoderProcess:
        commands.append(cmd)
        return process

    monkeypatch.setattr(ffmpeg_client.subprocess, "Popen", popen)
    return commands


def test_native_crop_decodes_one_cropped_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    pixels = np.arange(4 * 6 * 3, dtype=np.uint8)
    decoded = _decode(monkeypatch, _DecoderProcess(pixels.tobytes()))
    client = _client(monkeypatch, _Commands())

    image = client.extract_cropped_frame_at(SOURCE, 754.1234, (100, 200, 6, 4))

    assert image is not None
    assert np.array_equal(image, pixels.reshape(4, 6, 3))
    (command,) = decoded
    assert " ".join(command[command.index("-ss") :]) == (
        f"-ss 754.123 -i {SOURCE} -map 0:v:0 -an -sn -frames:v 1 -vf crop=6:4:100:200 "
        "-f rawvideo -pix_fmt bgr24 pipe:1"
    )


@pytest.mark.parametrize(
    ("filters", "transfer", "video_filters"),
    [
        (FILTERS, HLG, f"crop=60:40:0:0,scale=6:4,{HDR_TO_SDR_FILTER}"),
        (FILTERS, "bt709", "crop=60:40:0:0,scale=6:4"),
        (MINIMAL_FILTERS, HLG, "crop=60:40:0:0,scale=6:4"),
    ],
)
def test_hdr_crop_is_tone_mapped_after_cropping_when_supported(
    monkeypatch: pytest.MonkeyPatch, filters: str, transfer: str, video_filters: str
) -> None:
    decoded = _decode(monkeypatch, _DecoderProcess(bytes(6 * 4 * 3)))
    client = _client(monkeypatch, _Commands(filters))

    image = client.extract_cropped_frame_at(
        SOURCE, 1.0, (0, 0, 60, 40), (6, 4), color_transfer=transfer, video_stream_index=2
    )

    assert image is not None
    assert image.shape == (4, 6, 3)
    assert _option(decoded[0], "-vf") == video_filters
    assert _option(decoded[0], "-map") == "0:2"


def test_time_after_the_last_frame_returns_no_image(monkeypatch: pytest.MonkeyPatch) -> None:
    _decode(monkeypatch, _DecoderProcess(b""))

    assert (
        _client(monkeypatch, _Commands()).extract_cropped_frame_at(SOURCE, 99.0, (0, 0, 6, 4))
        is None
    )


def test_failed_decoder_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _decode(monkeypatch, _DecoderProcess(b"", returncode=1, stderr=b"moov atom not found"))
    client = _client(monkeypatch, _Commands())

    with pytest.raises(RuntimeError, match="moov atom not found"):
        client.extract_cropped_frame_at(SOURCE, 0.0, (0, 0, 6, 4))


@pytest.mark.parametrize(
    "rect", [(1, 0, 6, 4), (0, 0, 5, 4), (0, 0, 0, 4), (-2, 0, 6, 4), (0, 0, 6, 1)]
)
def test_rectangles_that_ffmpeg_would_change_are_rejected(
    monkeypatch: pytest.MonkeyPatch, rect: tuple[int, int, int, int]
) -> None:
    client = _client(monkeypatch, _Commands())

    with pytest.raises(ValueError, match="even"):
        client.extract_cropped_frame_at(SOURCE, 0.0, rect)
