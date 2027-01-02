"""Finds moments at which somebody may have entered the water, without any paid model.

The user marks the re-entry zone of each team in the review video. The scan decodes that video once
at a few frames per second and lists the moments at which a zone gets busy while the camera stands
still. It does not know who came or left; it only tells where looking is worth it.
"""

from __future__ import annotations

import threading
import time
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import numpy as np

from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient
from video_analyzer.studio.analysis_store import StudioAnalysisStore
from video_analyzer.studio.draft_models import StudioAnalysisDraft
from video_analyzer.studio.errors import (
    StudioDraftNotFoundError,
    StudioProjectBusyError,
    StudioProjectStorageError,
    StudioReentryScanError,
    StudioReviewNotReadyError,
    StudioScanBusyError,
)
from video_analyzer.studio.match_clock import MatchPeriods, PeriodClock, clocks_of_draft
from video_analyzer.studio.project_models import (
    StudioProject,
    StudioSegmentMap,
    StudioStitchState,
)
from video_analyzer.studio.protocol_models import GUEST, HOME
from video_analyzer.studio.reentry_models import (
    DetectReentryRequest,
    DetectReentryResponse,
    ReentryActivityHint,
    StudioReentryZone,
)
from video_analyzer.studio.reentry_scoring import (
    ActivityPeak,
    ZoneActivityMeter,
    find_peaks,
    smoothed,
)

SCAN_WIDTH = 640
"""Width of the decoded frames; a swimmer is still some 20 pixels wide."""
# Right before and after a cut nothing can be compared.
BORDER_MARGIN_SEC = 1.5
_SMOOTHING_SEC = 2.0
# A native crop needs a second or two, so a decoder is free again soon.
_DECODER_WAIT_SEC = 10.0
# A draft whose video is longer or shorter was made from another review video.
_SAME_VIDEO_TOLERANCE_SEC = 1.0
_TIME_DECIMALS = 3


@dataclass(frozen=True, slots=True)
class _Sighting:
    """A peak in one zone."""

    zone: StudioReentryZone
    peak: ActivityPeak


class StudioReentryDetector:
    """Scans review videos, one at a time."""

    def __init__(
        self,
        analyses: StudioAnalysisStore,
        ffmpeg: FFmpegClient,
        decoder_slots: threading.BoundedSemaphore | None = None,
    ) -> None:
        """Create the detector.

        Args:
            analyses: Holds the projects and their drafts.
            ffmpeg: Decodes the review videos.
            decoder_slots: Limit of simultaneous decoders to share with the Loupe.
        """
        self._projects = analyses.projects
        self._analyses = analyses
        self._ffmpeg = ffmpeg
        self._decoder_slots = decoder_slots or threading.BoundedSemaphore(1)
        # A scan uses all processor cores, so a second one would only slow down both.
        self._scan_slot = threading.BoundedSemaphore(1)
        self._closed = threading.Event()

    def detect(self, project_id: UUID, request: DetectReentryRequest) -> DetectReentryResponse:
        """Scan the review video of a project.

        Args:
            project_id: Stitched project.
            request: Zones and options. With ``save_to_project`` the zones and the hints replace
                the stored ones.

        Raises:
            StudioProjectBusyError: The project is being stitched, or its review video was
                replaced during the scan.
            StudioProjectNotFoundError: The project does not exist.
            StudioProjectStorageError: The project cannot be read or written.
            StudioReentryScanError: The review video could not be decoded.
            StudioReviewNotReadyError: The project has no review video yet.
            StudioScanBusyError: Another scan is running.
        """
        started = time.monotonic()
        project = self._projects.get(project_id)
        stitch = project.stitch_state
        if stitch.is_active:
            raise StudioProjectBusyError("The project is being stitched; wait or cancel that.")
        segment_map = stitch.segment_map
        video = self._projects.review_video(project)
        if segment_map is None or video is None:
            raise StudioReviewNotReadyError("The project has no review video yet; stitch it first.")
        scan = _Scan(segment_map, request)
        hints: list[ReentryActivityHint] = []
        if scan.used_zone_count:  # Otherwise the video has nothing to show.
            with self._slots():
                self._read(video, scan)
            hints = scan.hints(self._stoppages(project_id, stitch))
        if request.save_to_project:
            self._save(project_id, stitch, request.zones, hints)
        return DetectReentryResponse(
            project_id=project_id,
            sample_fps=request.sample_fps,
            elapsed_sec=round(time.monotonic() - started, _TIME_DECIMALS),
            zones_scanned=scan.used_zone_count,
            reentry_activity_hints=hints,
        )

    def shutdown(self) -> None:
        """Stop a running scan and refuse new ones."""
        self._closed.set()

    @contextmanager
    def _slots(self) -> Iterator[None]:
        """Hold the only place for a scan and one decoder."""
        if not self._scan_slot.acquire(blocking=False):
            raise StudioScanBusyError("Another video is being scanned; retry when it is done.")
        try:
            if not self._decoder_slots.acquire(timeout=_DECODER_WAIT_SEC):
                raise StudioScanBusyError("All video decoders are busy; retry in a moment.")
            try:
                yield
            finally:
                self._decoder_slots.release()
        finally:
            self._scan_slot.release()

    def _read(self, video: Path, scan: _Scan) -> None:
        segment_map = scan.segment_map
        frames = self._ffmpeg.iter_sampled_frames(
            video,
            scan.sample_fps,
            (segment_map.review_width, segment_map.review_height),
            output_width=SCAN_WIDTH,
            duration_sec=segment_map.total_duration_sec,
            cancel_event=self._closed,
        )
        try:
            for frame in frames:
                scan.add(frame)
        except FFmpegCancelledError as exc:
            raise StudioScanBusyError("The service is stopping.") from exc
        except (RuntimeError, TimeoutError) as exc:
            raise StudioReentryScanError(f"The review video could not be decoded: {exc}") from exc

    def _stoppages(self, project_id: UUID, stitch: StudioStitchState) -> dict[int, PeriodClock]:
        """Return when play stood still, if there is a draft of the same video."""
        try:
            draft = self._analyses.draft(project_id)
        except (StudioDraftNotFoundError, StudioProjectStorageError):
            return {}
        return clocks_of_draft(draft.time_anchors) if _is_made_from(draft, stitch) else {}

    def _save(
        self,
        project_id: UUID,
        scanned: StudioStitchState,
        zones: Sequence[StudioReentryZone],
        hints: Sequence[ReentryActivityHint],
    ) -> None:
        def change(project: StudioProject) -> StudioProject:
            if _video_of(project.stitch_state) != _video_of(scanned):
                raise StudioProjectBusyError(
                    "The review video was replaced during the scan; scan the new one."
                )
            return project.model_copy(
                update={"reentry_zones": list(zones), "reentry_activity_hints": list(hints)}
            )

        self._projects.update(project_id, change)


def _video_of(stitch: StudioStitchState) -> tuple[object, ...]:
    """Return what tells a review video from another one, which may have an equal segment map."""
    return stitch.stitch_id, stitch.completed_at, stitch.segment_map


def _is_made_from(draft: StudioAnalysisDraft, stitch: StudioStitchState) -> bool:
    """Whether a draft describes the current review video.

    A video without an id is older than these ids. Then its length and its age have to do.
    """
    if stitch.stitch_id is not None:
        return draft.stitch_id == stitch.stitch_id
    if stitch.segment_map is None:
        return False
    difference = draft.video_metadata.duration_sec - stitch.segment_map.total_duration_sec
    is_newer = stitch.completed_at is None or draft.created_at >= stitch.completed_at
    return is_newer and abs(difference) <= _SAME_VIDEO_TOLERANCE_SEC


class _Scan:
    """Collects the activity of all zones, one sample per decoded frame."""

    def __init__(self, segment_map: StudioSegmentMap, request: DetectReentryRequest) -> None:
        self.segment_map = segment_map
        self.sample_fps = request.sample_fps
        self._request = request
        self._periods = MatchPeriods(segment_map)
        recorded = {span.period_number for span in self._periods.spans}
        self._zones = [
            zone for zone in request.zones if any(zone.applies_to(period) for period in recorded)
        ]
        self._meter = ZoneActivityMeter(
            [(zone.x, zone.y, zone.w, zone.h) for zone in self._zones], request.sample_fps
        )
        self._starts = [segment.stitched_start_sec for segment in segment_map.segments]
        self._borders = [*self._starts, segment_map.total_duration_sec]
        self._segment = 0
        self._samples: list[list[float]] = []

    @property
    def used_zone_count(self) -> int:
        """Number of zones that belong to a team in a recorded period."""
        return len(self._zones)

    def add(self, frame_bgr: np.ndarray) -> None:
        """Measure the next frame."""
        time_sec = self._time_of(len(self._samples))
        segment = bisect_right(self._starts, time_sec) - 1
        if segment != self._segment:
            self._segment = segment
            self._meter.reset()
        activity = self._meter.measure(frame_bgr)
        is_near_cut = any(abs(time_sec - border) <= BORDER_MARGIN_SEC for border in self._borders)
        period = self._periods.at(time_sec).period_number
        self._samples.append(
            [
                value if zone.applies_to(period) and not is_near_cut else np.nan
                for zone, value in zip(self._zones, activity, strict=True)
            ]
        )

    def hints(self, clocks: dict[int, PeriodClock]) -> list[ReentryActivityHint]:
        """Return the remarkable moments of both teams in time order.

        Args:
            clocks: Tell when play stood still.
        """
        sightings = list(self._sightings())
        found = [
            self._hint(sighting, clocks)
            for side in (HOME, GUEST)
            for sighting in self._strongest([s for s in sightings if s.zone.team_side == side])
        ]
        return sorted(found, key=lambda hint: (hint.video_time_sec, hint.team_side))

    def _sightings(self) -> Iterator[_Sighting]:
        if not self._zones:
            return
        samples = np.asarray(self._samples, dtype=float).reshape(-1, len(self._zones))
        width = round(_SMOOTHING_SEC * self.sample_fps)
        for zone, values in zip(self._zones, samples.T, strict=True):
            for peak in find_peaks(smoothed(values, width), self._request.sensitivity):
                yield _Sighting(zone, peak)

    def _strongest(self, sightings: Sequence[_Sighting]) -> list[_Sighting]:
        """Keep the strongest of all peaks of a team that are close together."""
        kept: list[_Sighting] = []
        for sighting in sorted(sightings, key=lambda s: (-s.peak.score, s.peak.index)):
            distances = (abs(sighting.peak.index - other.peak.index) for other in kept)
            if all(d / self.sample_fps >= self._request.min_gap_sec for d in distances):
                kept.append(sighting)
        return kept

    def _hint(self, sighting: _Sighting, clocks: dict[int, PeriodClock]) -> ReentryActivityHint:
        peak = sighting.peak
        time_sec = self._time_of(peak.index)
        period = self._periods.at(time_sec).period_number
        clock = clocks.get(period)
        stoppages = clock.stoppages if clock is not None else ()
        # A busy zone may have several peaks, and each of them gets its own part of that time.
        gap_sec = self._request.min_gap_sec
        return ReentryActivityHint(
            team_side=sighting.zone.team_side,
            period_number=period,
            video_time_sec=time_sec,
            start_sec=max(self._time_of(peak.first), round(time_sec - gap_sec, _TIME_DECIMALS), 0),
            end_sec=min(self._time_of(peak.last), round(time_sec + gap_sec, _TIME_DECIMALS)),
            score=round(peak.score, _TIME_DECIMALS),
            during_stoppage=any(start <= time_sec <= end for start, end in stoppages),
        )

    def _time_of(self, index: int) -> float:
        return round(index / self.sample_fps, _TIME_DECIMALS)
