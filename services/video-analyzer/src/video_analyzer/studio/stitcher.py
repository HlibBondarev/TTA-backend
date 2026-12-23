"""Stitches the period clips of a project into one seekable SDR review video.

Every clip is first transcoded into a segment with the same canvas, frame rate and audio layout.
The segments are then joined without re-encoding, and their measured durations become the
:class:`StudioSegmentMap` that leads from review time back to the source clips.
"""

from __future__ import annotations

import os
import shutil
import threading
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from video_analyzer.media.ffmpeg_client import (
    FFmpegCancelledError,
    FFmpegClient,
    ReviewSegmentLayout,
    VideoProbeResult,
)
from video_analyzer.studio.errors import StudioNoClipsError, StudioSourceMissingError
from video_analyzer.studio.geometry import fit_into_canvas, normalized_box, review_canvas
from video_analyzer.studio.project_models import (
    StudioClipProbe,
    StudioPeriodClip,
    StudioSegmentEntry,
    StudioSegmentMap,
)
from video_analyzer.studio.project_store import REVIEW_VIDEO_FILENAME, STITCH_TMP_DIRNAME

MAX_REVIEW_FPS = 30.0

STAGE_PROBING = "probing"
STAGE_TRANSCODING = "transcoding"
STAGE_JOINING = "joining"
# Windows cannot replace a file that a video player still reads.
STAGE_WAITING_FOR_PLAYER = "waiting_for_player_to_close"

_PROBING_PERCENT = 1
_TRANSCODING_START_PERCENT = 5
_TRANSCODING_END_PERCENT = 90
_JOINING_PERCENT = 92
_PUBLISHING_PERCENT = 98
_PUBLISH_RETRY_SEC = 0.5
_FPS_DECIMALS = 3
_TIME_DECIMALS = 6
_CONCAT_LIST_FILENAME = "concat_list.txt"
_JOINED_FILENAME = "joined.mp4"

ProgressCallback = Callable[[str, int], None]
"""Receives the current stage and the overall progress in percent."""
ProbedCallback = Callable[[list[StudioPeriodClip]], None]
"""Receives the clips completed with their measured metadata."""


@dataclass(frozen=True, slots=True)
class StitchResult:
    """What a finished stitch produced."""

    segment_map: StudioSegmentMap
    review_video_probe: StudioClipProbe


@dataclass(frozen=True, slots=True)
class _Source:
    """A clip with everything needed to transcode it."""

    clip: StudioPeriodClip
    probe: VideoProbeResult
    layout: ReviewSegmentLayout


@dataclass(frozen=True, slots=True)
class _Segment:
    """A transcoded clip."""

    path: Path
    duration_sec: float


def require_source_files(clips: Sequence[StudioPeriodClip]) -> None:
    """Check that there is something to stitch and that every source file is on disk.

    Raises:
        StudioNoClipsError: There are no clips.
        StudioSourceMissingError: At least one source file does not exist.
    """
    if not clips:
        raise StudioNoClipsError("The project has no period clips to stitch.")
    missing = [clip.local_path for clip in clips if not Path(clip.local_path).is_file()]
    if missing:
        raise StudioSourceMissingError(f"Source clip not found: {', '.join(missing)}")


def plan_review_layouts(probes: Sequence[VideoProbeResult]) -> list[ReviewSegmentLayout]:
    """Derive the uniform review format from the first clip and place every clip on its canvas."""
    first = probes[0]
    width, height = review_canvas(first.width, first.height)
    return [
        ReviewSegmentLayout(
            canvas_width=width,
            canvas_height=height,
            fps=min(MAX_REVIEW_FPS, round(first.fps, _FPS_DECIMALS)),
            content_rect=fit_into_canvas(probe.width, probe.height, width, height),
            has_audio=any(probe.has_audio for probe in probes),
        )
        for probe in probes
    ]


class StudioStitcher:
    """Produces ``match_review_1080p.mp4`` and its segment map in a project folder."""

    def __init__(self, ffmpeg: FFmpegClient) -> None:
        self._ffmpeg = ffmpeg

    def stitch(
        self,
        clips: Sequence[StudioPeriodClip],
        project_dir: Path,
        *,
        on_probed: ProbedCallback,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> StitchResult:
        """Stitch the clips in the given order and atomically replace the review video.

        An existing review video stays untouched unless the new one is complete and readable.

        Args:
            clips: Clips in match order.
            project_dir: Existing folder that receives the review video and the temp files.
            on_probed: Called once, before the first transcode.
            on_progress: Called whenever the stage or the progress changes.
            cancel_event: Stops the stitch as soon as it is set.

        Raises:
            FFmpegCancelledError: ``cancel_event`` was set.
            StudioNoClipsError: There are no clips.
            StudioSourceMissingError: At least one source file does not exist.
            RuntimeError: FFmpeg or ffprobe failed.
            OSError: The disk could not be written, or a command timed out.
        """
        require_source_files(clips)
        on_progress(STAGE_PROBING, _PROBING_PERCENT)
        sources = self._probe_sources(clips, cancel_event)
        on_probed([_with_probe(source.clip, source.probe) for source in sources])
        tmp_dir = project_dir / STITCH_TMP_DIRNAME
        shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(exist_ok=True)
        try:
            segments = self._transcode_all(sources, tmp_dir, on_progress, cancel_event)
            on_progress(STAGE_JOINING, _JOINING_PERCENT)
            joined = self._join(segments, tmp_dir, cancel_event)
            # Probed before it is published: an unreadable file must not replace a good video.
            review_probe = _clip_probe(self._ffmpeg.probe(joined, cancel_event))
            _publish(joined, project_dir / REVIEW_VIDEO_FILENAME, on_progress, cancel_event)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return StitchResult(_build_segment_map(sources, segments), review_probe)

    def _probe_sources(
        self, clips: Sequence[StudioPeriodClip], cancel_event: threading.Event
    ) -> list[_Source]:
        probes = [self._ffmpeg.probe(Path(clip.local_path), cancel_event) for clip in clips]
        layouts = plan_review_layouts(probes)
        return [
            _Source(clip, probe, layout)
            for clip, probe, layout in zip(clips, probes, layouts, strict=True)
        ]

    def _transcode_all(
        self,
        sources: Sequence[_Source],
        tmp_dir: Path,
        on_progress: ProgressCallback,
        cancel_event: threading.Event,
    ) -> list[_Segment]:
        total_sec = sum(source.probe.duration_sec for source in sources)
        finished_sec = 0.0
        segments: list[_Segment] = []
        for index, source in enumerate(sources):
            on_progress(
                f"{STAGE_TRANSCODING} {index + 1}/{len(sources)}",
                _transcoding_percent(finished_sec / total_sec),
            )
            path = tmp_dir / f"seg_{index:04d}.mp4"
            self._ffmpeg.transcode_review_segment(
                Path(source.clip.local_path), source.probe, path, source.layout, cancel_event
            )
            duration_sec = self._ffmpeg.probe_video_duration(path, cancel_event)
            segments.append(_Segment(path, duration_sec))
            finished_sec += source.probe.duration_sec
        return segments

    def _join(
        self, segments: Sequence[_Segment], tmp_dir: Path, cancel_event: threading.Event
    ) -> Path:
        """Return one video file with all segments; a single segment already is that file."""
        if len(segments) == 1:
            return segments[0].path
        list_path = tmp_dir / _CONCAT_LIST_FILENAME
        list_path.write_text(_concat_list(segments), encoding="ascii", newline="\n")
        total_sec = sum(segment.duration_sec for segment in segments)
        return self._ffmpeg.concat_review_segments(
            list_path, tmp_dir / _JOINED_FILENAME, total_sec, cancel_event
        )


def _transcoding_percent(finished_fraction: float) -> int:
    span = _TRANSCODING_END_PERCENT - _TRANSCODING_START_PERCENT
    return _TRANSCODING_START_PERCENT + int(span * finished_fraction)


def _concat_list(segments: Sequence[_Segment]) -> str:
    """Name the segments relative to the list file, so no other path reaches the demuxer.

    The explicit durations place each segment by its video length, never by longer audio.
    """
    return "".join(
        f"file '{segment.path.name}'\nduration {segment.duration_sec:.6f}\n" for segment in segments
    )


def _publish(
    source: Path,
    destination: Path,
    on_progress: ProgressCallback,
    cancel_event: threading.Event,
) -> None:
    """Move the finished video into place, waiting while a player still reads the old one."""
    if _try_replace(source, destination):
        return
    on_progress(STAGE_WAITING_FOR_PLAYER, _PUBLISHING_PERCENT)
    while not _try_replace(source, destination):
        if cancel_event.wait(_PUBLISH_RETRY_SEC):
            raise FFmpegCancelledError("Stitch cancelled while the old review video was in use.")


def _try_replace(source: Path, destination: Path) -> bool:
    """Replace the file; return ``False`` while another program keeps the old one open."""
    try:
        os.replace(source, destination)
    except PermissionError:
        if not destination.exists():
            raise
        return False
    return True


def _clip_probe(probe: VideoProbeResult) -> StudioClipProbe:
    return StudioClipProbe.model_validate(asdict(probe))


def _with_probe(clip: StudioPeriodClip, probe: VideoProbeResult) -> StudioPeriodClip:
    return clip.model_copy(update={"probe": _clip_probe(probe)})


def _build_segment_map(
    sources: Sequence[_Source], segments: Sequence[_Segment]
) -> StudioSegmentMap:
    layout = sources[0].layout
    entries: list[StudioSegmentEntry] = []
    start_sec = 0.0
    for source, segment in zip(sources, segments, strict=True):
        end_sec = round(start_sec + segment.duration_sec, _TIME_DECIMALS)
        entries.append(_segment_entry(len(entries), source, start_sec, end_sec))
        start_sec = end_sec
    return StudioSegmentMap(
        total_duration_sec=start_sec,
        review_width=layout.canvas_width,
        review_height=layout.canvas_height,
        review_fps=layout.fps,
        segments=entries,
    )


def _segment_entry(
    index: int, source: _Source, start_sec: float, end_sec: float
) -> StudioSegmentEntry:
    clip, probe, layout = source.clip, source.probe, source.layout
    return StudioSegmentEntry(
        segment_index=index,
        clip_id=clip.clip_id,
        period_number=clip.period_number,
        order_in_period=clip.order_in_period,
        source_path=clip.local_path,
        source_duration_sec=probe.duration_sec,
        source_width=probe.width,
        source_height=probe.height,
        source_fps=probe.fps,
        source_video_stream_index=probe.video_stream_index,
        source_color_transfer=probe.color_transfer,
        stitched_start_sec=start_sec,
        stitched_end_sec=end_sec,
        content_box_normalized=normalized_box(
            layout.content_rect, layout.canvas_width, layout.canvas_height
        ),
    )
