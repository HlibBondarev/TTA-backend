"""Match Studio with a real FFmpeg: stitch, seek and native crops of tiny clips (#277).

The clips change their color at known times and places, so the color of a decoded pixel tells which
clip, moment and region it was taken from.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import cv2
import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from tests.protocol_support import FakeProtocolParser, lineup_id, studio_payload
from tests.studio_analysis_support import (
    ACTOR_BOX,
    OTHER_BOX,
    PERIOD_END,
    PERIOD_START,
    FakeCapResolver,
    FakeVision,
    heard,
    match_periods,
    presence,
    protocol_of,
    seen,
)
from tests.studio_support import (
    HLG,
    create_request,
    make_clip,
    wait_for_stitch,
    wait_until_stopped,
)
from tests.studio_workspace import FakeStudio, wait_for_job
from tests.test_orchestrator_and_api import _build_mock_orchestrator
from video_analyzer.api.app import create_app
from video_analyzer.config import INTERNAL_API_KEY_HEADER, Settings
from video_analyzer.media.ffmpeg_client import FFmpegClient, VideoChunk
from video_analyzer.studio.aligned_match import PlacedRow, Placement
from video_analyzer.studio.draft_models import StudioReattributeRequest
from video_analyzer.studio.dual_vision import PhysicalChunkResult
from video_analyzer.studio.project_models import StudioStitchState
from video_analyzer.studio.protocol_refiner import (
    ProtocolRefiner,
    RefinementJob,
    RefinementOptions,
)
from video_analyzer.studio.row_locator import BaseRowLocator, RowSighting
from video_analyzer.studio.stitcher import plan_review_layouts

FFMPEG, FFPROBE = shutil.which("ffmpeg") or "", shutil.which("ffprobe") or ""
pytestmark = pytest.mark.skipif(not (FFMPEG and FFPROBE), reason="needs ffmpeg and ffprobe")

API_KEY = "secret-test-key"
RED, GREEN, BLUE, WHITE = (0, 0, 255), (0, 255, 0), (255, 0, 0), (255, 255, 255)
_COLOR_TOLERANCE = 40
_FRAME_TOLERANCE_SEC = 0.05


def _ffmpeg(*args: str) -> None:
    subprocess.run([FFMPEG, "-y", "-v", "error", *args], check=True, timeout=60)


def _ffprobe(path: Path, entries: str) -> list[str]:
    """Return one comma-separated line per stream."""
    command = [FFPROBE, "-v", "error", "-show_entries", entries, "-of", "csv=p=0", str(path)]
    completed = subprocess.run(command, check=True, capture_output=True, text=True, timeout=60)
    return completed.stdout.split()


def _wide_clip_with_sound(path: Path) -> None:
    """2 s of 16:9: red, and from 1 s on blue in the right half; the sound lasts much longer."""
    blue_half = "drawbox=x=iw/2:w=iw/2:h=ih:color=blue:t=fill:enable='gte(t,1)'"
    _ffmpeg(
        *("-f", "lavfi", "-i", f"color=red:s=640x360:r=30:d=2,{blue_half}"),
        *("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=6"),
        *("-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(path)),
    )


def _narrow_silent_clip(path: Path) -> None:
    """1.6 s of 4:3 at another frame rate: green with a white top left quarter."""
    white_quarter = "drawbox=w=iw/2:h=ih/2:color=white:t=fill"
    _ffmpeg(
        *("-f", "lavfi", "-i", f"color=lime:s=480x360:r=25:d=1.6,{white_quarter}"),
        *("-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)),
    )


@dataclass(frozen=True)
class _StitchedMatch:
    client: TestClient
    url: str
    state: StudioStitchState
    review_video: Path

    def get(self, path: str, **request: object) -> httpx.Response:
        """Request media like a browser element: with a token and without the API key."""
        token = self.client.post(f"{self.url}/media-token").json()["token"]
        response = self.client.get(
            f"{self.url}/{path}",
            params={"token": token} | request.pop("params", {}),  # type: ignore[operator]
            headers={INTERNAL_API_KEY_HEADER: ""} | request.pop("headers", {}),  # type: ignore[operator]
        )
        assert API_KEY not in str(response.request.url)
        return response


@pytest.fixture(scope="module")
def match(tmp_path_factory: pytest.TempPathFactory) -> Iterator[_StitchedMatch]:
    """Stitch both clips through the API; period 2 is missing."""
    folder = tmp_path_factory.mktemp("матч")
    wide, narrow = folder / "1-період.mp4", folder / "3-період(ч-1).mp4"
    _wide_clip_with_sound(wide)
    _narrow_silent_clip(narrow)
    settings = Settings(
        _env_file=None,
        internal_api_key=API_KEY,
        studio_projects_dir=str(folder / "проєкти"),
        ffmpeg_video_encoder="libx264",
    )
    app = create_app(settings, _build_mock_orchestrator(folder), FakeProtocolParser())
    with TestClient(app, headers={INTERNAL_API_KEY_HEADER: API_KEY}) as client:
        clips = [
            {"periodNumber": period, "orderInPeriod": 0, "localPath": str(path)}
            for period, path in ((3, narrow), (1, wide))
        ]
        body = {"studioSnapshot": studio_payload(), "periodClips": clips}
        project_id = client.post("/v1/studio/projects", json=body).json()["projectId"]
        url = f"/v1/studio/projects/{project_id}"
        assert client.post(f"{url}/stitch").status_code == 202
        store = app.state.studio_services.store
        state = wait_for_stitch(store, UUID(project_id))
        assert state.status == "completed", state.error_message
        wait_until_stopped(app.state.studio_services.stitch_manager, UUID(project_id))
        review_video = store.review_video(store.get(UUID(project_id)))
        assert review_video is not None
        yield _StitchedMatch(client, url, state, review_video)


def _stream_durations(path: Path) -> dict[str, float]:
    lines = (line.split(",") for line in _ffprobe(path, "stream=codec_type,duration"))
    return {kind: float(duration) for kind, duration in lines}


def _assert_color(image: np.ndarray, x: float, y: float, expected: tuple[int, int, int]) -> None:
    """Compare the pixel at a relative position with a BGR color."""
    height, width = image.shape[:2]
    pixel = image[int(y * (height - 1)), int(x * (width - 1))]
    assert np.abs(pixel.astype(int) - expected).max() <= _COLOR_TOLERANCE, (pixel, expected)


def _review_frame(match: _StitchedMatch, time_sec: float) -> np.ndarray:
    frame = FFmpegClient().extract_cropped_frame_at(match.review_video, time_sec, (0, 0, 640, 360))
    assert frame is not None
    return frame


def test_review_video_has_uniform_streams_and_a_drift_free_map(match: _StitchedMatch) -> None:
    segment_map, probe = match.state.segment_map, match.state.review_video_probe
    assert segment_map is not None
    assert probe is not None

    assert (probe.width, probe.height, probe.codec_name) == (640, 360, "h264")
    assert probe.has_audio
    assert probe.color_transfer == "bt709"
    assert [segment.period_number for segment in segment_map.segments] == [1, 3]
    assert segment_map.segments[1].content_box_normalized == (0.125, 0.0, 0.875, 1.0)
    durations = _stream_durations(match.review_video)
    assert durations["video"] == pytest.approx(segment_map.total_duration_sec, abs=0.001)
    assert durations["video"] == pytest.approx(3.6, abs=_FRAME_TOLERANCE_SEC)
    # Neither the longer sound of the first clip nor the added silence outlasts the picture.
    assert durations["audio"] == pytest.approx(durations["video"], abs=_FRAME_TOLERANCE_SEC)
    assert not (match.review_video.parent / "_stitch_tmp").exists()


def test_review_video_supports_range_requests(match: _StitchedMatch) -> None:
    data = match.review_video.read_bytes()

    first = match.get("review-video", headers={"Range": "bytes=0-1023"})
    outside = match.get("review-video", headers={"Range": f"bytes={len(data)}-"})

    assert first.status_code == 206
    assert first.headers["Content-Range"] == f"bytes 0-1023/{len(data)}"
    assert first.headers["Content-Type"] == "video/mp4"
    assert first.content == data[:1024]
    assert first.content[4:8] == b"ftyp"
    # The index comes before the media data, so a browser can seek right away.
    assert data.index(b"moov") < data.index(b"mdat")
    assert outside.status_code == 416


@pytest.mark.parametrize(
    ("time_sec", "left", "right"),
    [(0.5, RED, RED), (0.95, RED, RED), (1.05, RED, BLUE), (1.95, RED, BLUE)],
)
def test_crop_and_review_video_show_the_same_moment(
    match: _StitchedMatch, time_sec: float, left: tuple, right: tuple
) -> None:
    response = match.get("native-crop", params={"videoTimeSec": time_sec, "format": "png"})

    assert response.status_code == 200
    assert response.headers["X-Studio-Period-Number"] == "1"
    assert response.headers["X-Studio-Native-Crop-Rect"] == "0,0,640,360"
    crop = cv2.imdecode(np.frombuffer(response.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    for image in (crop, _review_frame(match, time_sec)):
        _assert_color(image, 0.25, 0.5, left)
        _assert_color(image, 0.75, 0.5, right)


def test_crop_of_a_letterboxed_clip_excludes_the_black_bars(match: _StitchedMatch) -> None:
    review = _review_frame(match, 3.0)
    _assert_color(review, 0.05, 0.5, (0, 0, 0))
    _assert_color(review, 0.3, 0.25, WHITE)
    _assert_color(review, 0.7, 0.75, GREEN)

    whole = match.get("native-crop", params={"videoTimeSec": 3.0})
    corner = match.get(
        "native-crop", params={"videoTimeSec": 3.59, "x": 0.5, "y": 0.5, "w": 0.5, "h": 0.5}
    )

    assert whole.headers["Content-Type"] == "image/jpeg"
    assert whole.headers["X-Studio-Period-Number"] == "3"
    assert float(whole.headers["X-Studio-Source-Offset-Sec"]) == pytest.approx(1.0, abs=0.04)
    assert whole.headers["X-Studio-Native-Crop-Rect"] == "0,0,480,360"
    image = cv2.imdecode(np.frombuffer(whole.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (360, 480, 3)
    _assert_color(image, 0.02, 0.02, WHITE)
    _assert_color(image, 0.98, 0.98, GREEN)
    assert corner.headers["X-Studio-Native-Crop-Rect"] == "240,180,240,180"
    image = cv2.imdecode(np.frombuffer(corner.content, dtype=np.uint8), cv2.IMREAD_COLOR)
    assert image.shape == (180, 240, 3)
    _assert_color(image, 0.02, 0.02, GREEN)


def test_unplugged_source_clip_is_404_while_the_review_video_still_plays(
    match: _StitchedMatch,
) -> None:
    assert match.state.segment_map is not None
    source = Path(match.state.segment_map.segments[0].source_path)
    hidden = source.with_suffix(".unplugged")
    source.rename(hidden)
    try:
        crop = match.get("native-crop", params={"videoTimeSec": 0.0})
        video = match.get("review-video", headers={"Range": "bytes=0-0"})
    finally:
        hidden.rename(source)

    assert (crop.status_code, video.status_code) == (404, 206)
    assert "1-період.mp4" in crop.json()["detail"]


@pytest.mark.parametrize("encoder", ["libx264", "h264_qsv", "h264_nvenc", "h264_amf"])
def test_glittering_water_stays_below_the_bitrate_ceiling(tmp_path: Path, encoder: str) -> None:
    """Noise is the worst case of glittering water: every pixel changes in every frame."""
    source, segment = tmp_path / "noise.mkv", tmp_path / "segment.mp4"
    _ffmpeg(
        *("-f", "lavfi", "-i", "color=gray:s=640x360:r=30:d=4,noise=alls=60:allf=t"),
        *("-c:v", "libx264", "-preset", "ultrafast", "-qp", "10", str(source)),
    )
    client = FFmpegClient(video_encoder=encoder, hwaccel="none", review_max_bitrate_mbps=2)
    probe = client.probe(source)
    (layout,) = plan_review_layouts([probe])

    if client.transcode_review_segment(source, probe, segment, layout) != encoder:
        pytest.skip(f"this machine has no {encoder}")

    source_mbps, review_mbps = (
        path.stat().st_size * 8 / 1e6 / probe.duration_sec for path in (source, segment)
    )
    assert source_mbps > 20
    # The buffer lets a short clip exceed the ceiling for a moment.
    assert review_mbps < 3


def test_hdr_clip_becomes_sdr_in_the_review_video_and_in_crops(tmp_path: Path) -> None:
    """A red HLG clip tagged like those of an iPhone: 10 bit with BT.2020 colors."""
    # Hardware decoders for the lossless test codec take seconds to start.
    client = FFmpegClient(video_encoder="libx264", hwaccel="none")
    if not client.supports_hdr_tone_mapping():
        pytest.skip("this FFmpeg build has no zscale and tonemap filters")
    source, segment = tmp_path / "hdr.mkv", tmp_path / "segment.mp4"
    hdr_tags = f"setparams=color_primaries=bt2020:color_trc={HLG}:colorspace=bt2020nc:range=tv"
    _ffmpeg(
        *("-f", "lavfi", "-i", "color=0xC04040:s=320x180:r=30:d=0.5"),
        *("-vf", f"format=yuv420p10le,{hdr_tags}", "-c:v", "ffv1", str(source)),
    )
    probe = client.probe(source)
    (layout,) = plan_review_layouts([probe])

    client.transcode_review_segment(source, probe, segment, layout)
    review = client.extract_cropped_frame_at(segment, 0.2, (0, 0, 320, 180))
    crop, untouched = (
        client.extract_cropped_frame_at(source, 0.2, (0, 0, 64, 64), color_transfer=transfer)
        for transfer in (HLG, None)
    )

    assert probe.color_transfer == HLG
    assert _ffprobe(segment, "stream=pix_fmt,color_transfer") == ["yuv420p,bt709"]
    assert review is not None
    assert crop is not None
    assert untouched is not None
    # Both paths agree with each other; without tone mapping the red would look washed out.
    _assert_color(review, 0.5, 0.5, tuple(int(value) for value in crop[32, 32]))
    assert int(untouched[32, 32, 1]) - int(crop[32, 32, 1]) > _COLOR_TOLERANCE


# --------------------------------------------------------------------- dual-team analysis (#279)


class _WatchingVision(FakeVision):
    """Also notes what kind of video the chunks are."""

    def __init__(self, *args: Any, **values: Any) -> None:
        super().__init__(*args, **values)
        self.chunks: list[str] = []

    def analyze(self, chunk: VideoChunk, prompt: str) -> PhysicalChunkResult:
        self.chunks += _ffprobe(chunk.path, "stream=codec_name,width,height,r_frame_rate")
        return super().analyze(chunk, prompt)


def test_stitched_clips_are_analysed_with_crops_of_the_source(tmp_path: Path) -> None:
    """Only the models are fakes: the chunks, frames and crops come from real videos."""
    clips = []
    for period in (1, 2):
        clip = tmp_path / f"{period}-період.mp4"
        _ffmpeg(
            *("-f", "lavfi", "-i", "testsrc2=s=2560x1440:r=10:d=8"),
            *("-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(clip)),
        )
        clips.append(make_clip(clip, period))
    vision = _WatchingVision(
        [
            seen(4.0, "STEAL", actor_bbox_normalized=ACTOR_BOX),
            seen(12.0, "STEAL", "blue", actor_bbox_normalized=OTHER_BOX),
        ],
        [
            heard(0.0, PERIOD_START),
            heard(7.5, PERIOD_END),
            heard(8.5, PERIOD_START),
            heard(15.5, PERIOD_END),
        ],
    )
    studio = FakeStudio(
        tmp_path / "projects",
        vision,
        FakeCapResolver(white=7, blue=5),
        FFmpegClient(video_encoder="libx264", hwaccel="none"),
    )
    project_id = studio.store.create(create_request(clips=clips)).project_id
    stitches = studio.services().stitch_manager
    stitches.start(project_id)
    stitched = wait_for_job(studio.store, stitches, project_id)
    assert stitched.stitch_state.status == "completed", stitched.stitch_state

    draft = studio.analyze(project_id)
    benched = studio.manager.reattribute(
        project_id, StudioReattributeRequest(presences=[presence(lineup_id(1, 3), 0.0, 8.0)])
    )

    assert vision.chunks == ["h264,1280,720,4/1"]
    assert [(event.team_side, event.period_number) for event in draft.events] == [
        ("home", 1),
        ("guest", 2),
    ]
    assert [event.match_lineup_id for event in draft.events] == [lineup_id(1, 7), lineup_id(2, 5)]
    assert [event.match_lineup_id for event in benched.events] == [None, lineup_id(2, 5)]
    folder = studio.store.project_dir(project_id)
    assert not (folder / "_analysis_tmp").exists()
    calls = {call["color"]: call for call in studio.resolver.calls}
    for event, color in zip(draft.events, ("white", "blue"), strict=True):
        sheet = studio.analyses.crop_sheet(project_id, event.id).read_bytes()
        assert calls[color]["sheet"] == sheet
        # The same part of the picture has only 81 pixels in the review video.
        assert {crop.crop_bgr.shape[1] for crop in calls[color]["crops"]} == {108}
    stitches.shutdown()
    studio.manager.shutdown()


def test_a_protocol_row_is_looked_for_in_a_real_clip_with_sound(tmp_path: Path) -> None:
    mezzanine = tmp_path / "mezzanine.mp4"
    _ffmpeg(
        *("-f", "lavfi", "-i", "testsrc2=s=320x180:r=4:d=60"),
        *("-f", "lavfi", "-i", "sine=frequency=440:sample_rate=16000:duration=60"),
        *("-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(mezzanine)),
    )
    streams: list[list[str]] = []

    class WatchingLocator(BaseRowLocator):
        model_name = "fake"

        def locate(self, clip: bytes, *args: Any) -> RowSighting:
            path = tmp_path / "seen.mp4"
            path.write_bytes(clip)
            streams.append(_ffprobe(path, "stream=codec_type,r_frame_rate,duration"))
            return RowSighting(found=True, offset_sec=12.5, confidence=0.9)

    (row,) = protocol_of([(1, "7:30", "white", 5, "В")]).events
    rows = [PlacedRow(row, Placement.INTERPOLATED, 30.0)]
    refiner = ProtocolRefiner(
        FFmpegClient(video_encoder="libx264", hwaccel="none"),
        WatchingLocator(),
        RefinementOptions(half_window_sec=10.0),
    )

    report = refiner.refine(
        rows,
        RefinementJob(mezzanine, 4.0, match_periods((1, 60.0)), tmp_path, threading.Event()),
    )

    assert report.warnings == []
    assert (rows[0].placement, rows[0].video_time_sec) == (Placement.MATCHED, 32.5)
    ((video, audio),) = ([line.split(",") for line in lines] for lines in streams)
    assert video[:2] == ["video", "4/1"]
    assert audio[0] == "audio"
    assert float(video[2]) == pytest.approx(20.0, abs=0.3)
    assert float(audio[2]) == pytest.approx(20.0, abs=0.3)
