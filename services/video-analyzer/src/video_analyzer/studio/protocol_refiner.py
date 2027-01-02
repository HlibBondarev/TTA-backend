"""Looks again for the protocol rows whose time is only estimated (#285).

The alignment places an exclusion that Pass 1 overlooked between its neighbors, which may be off by
many seconds. A fast model therefore watches a short clip around every such estimate. It only has
to answer one question, so it finds what a look at the whole match missed. Nothing depends on it:
after any error the estimate stays.
"""

from __future__ import annotations

import logging
import math
import shutil
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from video_analyzer.config import Settings
from video_analyzer.gemini.batch_client import BatchRequest, GeminiBatchCancelledError
from video_analyzer.gemini.resilience import GeminiCallBlockedError
from video_analyzer.media.ffmpeg_client import FFmpegCancelledError, FFmpegClient
from video_analyzer.pass1.bbox import normalize_bbox
from video_analyzer.pipeline.parallel import ordered_parallel_map
from video_analyzer.schemas.draft import GeminiTokenUsage
from video_analyzer.studio.aligned_match import PlacedRow, Placement
from video_analyzer.studio.batch_session import REFINER_STAGE, BatchStage, StudioBatchSession
from video_analyzer.studio.batch_state import item_key
from video_analyzer.studio.match_clock import MatchPeriods, PeriodSpan
from video_analyzer.studio.protocol_models import DISQUALIFICATION_CODES, ProtocolActionCode
from video_analyzer.studio.row_locator import BaseRowLocator, GeminiRowLocator, RowSighting

logger = logging.getLogger(__name__)

TIMING_KEY = "protocolRefinement"

_Code = ProtocolActionCode
REFINED_CODES: frozenset[str] = frozenset(
    {_Code.EXCLUSION, _Code.PENALTY, _Code.UNREALIZED_PENALTY, _Code.TIMEOUT}
    | DISQUALIFICATION_CODES
)
"""Rows that a referee signal or a penalty throw makes easy to recognize in a short clip."""

_CLIPS_DIRNAME = "protocol_clips"
_TIME_DECIMALS = 3
# Rows of different clean times do not happen at the same moment.
_SHORTEST_GAP_SEC = 1.0
_SHORTEST_CLIP_SEC = 2.0
# After this many failures the model is probably unavailable, and waiting for it is pointless.
_MAX_FAILURES = 3


@dataclass(frozen=True, slots=True)
class RefinementOptions:
    """Limits of the closer look.

    Attributes:
        half_window_sec: How far before and after an estimate the clip reaches.
        max_rows: Most rows to look for in one match.
        min_confidence: Less certain answers are ignored.
        max_concurrency: Clips watched at the same time.
    """

    half_window_sec: float = 25.0
    max_rows: int = 30
    min_confidence: float = 0.65
    max_concurrency: int = 1


@dataclass(frozen=True, slots=True)
class RefinementJob:
    """The video to look at.

    Attributes:
        mezzanine: Small copy of the review video that Pass 1 left behind.
        mezzanine_fps: Its frame rate.
        periods: Periods that the video shows.
        work_dir: Folder for temporary files.
        cancel_event: Stops the work.
        batches: Batch jobs to use instead of single requests.
    """

    mezzanine: Path
    mezzanine_fps: float
    periods: MatchPeriods
    work_dir: Path
    cancel_event: threading.Event
    batches: StudioBatchSession | None = None

    def cut(self, ffmpeg: FFmpegClient, window: ClipWindow) -> Path:
        """Cut the clip of a row; the caller deletes it."""
        path = self.work_dir / _CLIPS_DIRNAME / f"row_{window.position:04d}.mp4"
        ffmpeg.cut_verification_clip(
            mezzanine_path=self.mezzanine,
            center_sec=window.start_sec,
            pre_sec=0.0,
            post_sec=window.duration_sec,
            out_path=path,
            cancel_event=self.cancel_event,
        )
        return path


@dataclass(slots=True)
class RefinementReport:
    """What the closer look found and what it cost."""

    refined_count: int = 0
    model_name: str | None = None
    usages: list[GeminiTokenUsage] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    timings_sec: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ClipWindow:
    """The part of the video that must show a row, if the video shows it at all.

    Attributes:
        position: Index of the row.
        start_sec: Start of the clip in the video.
        end_sec: End of the clip in the video.
    """

    position: int
    start_sec: float
    end_sec: float

    @property
    def duration_sec(self) -> float:
        """Length of the clip."""
        return self.end_sec - self.start_sec


_Found = tuple[ClipWindow, RowSighting]


class ProtocolRefiner:
    """Replaces estimated times of protocol rows with what a closer look shows."""

    def __init__(
        self, ffmpeg: FFmpegClient, locator: BaseRowLocator, options: RefinementOptions
    ) -> None:
        """Create the refiner.

        Args:
            ffmpeg: Cuts the clips.
            locator: Finds a row in a clip.
            options: Limits of the search.
        """
        self._ffmpeg = ffmpeg
        self._locator = locator
        self._options = options

    @classmethod
    def from_settings(cls, settings: Settings, ffmpeg: FFmpegClient) -> ProtocolRefiner | None:
        """Build the refiner of the service, or ``None`` if it is switched off."""
        if not settings.studio_protocol_refinement_enabled or not settings.gemini_api_key.strip():
            return None
        options = RefinementOptions(
            half_window_sec=settings.studio_protocol_refinement_half_window_sec,
            max_rows=settings.studio_protocol_refinement_max_rows,
            min_confidence=settings.studio_protocol_refinement_min_confidence,
            max_concurrency=settings.verifier_max_concurrency,
        )
        return cls(ffmpeg, GeminiRowLocator.from_settings(settings), options)

    def refine(self, rows: list[PlacedRow], job: RefinementJob) -> RefinementReport:
        """Look for every row whose time is estimated.

        Args:
            rows: Rows of the protocol in match order; found ones are replaced in place.
            job: Where to look.

        Returns:
            The number of found rows, the used tokens and the warnings.

        Raises:
            FFmpegCancelledError: ``job.cancel_event`` was set.
            GeminiBatchCancelledError: The same, noticed while waiting for a batch job.
        """
        started = time.monotonic()
        report = RefinementReport()
        windows = list(clip_windows(rows, job.periods, self._options.half_window_sec))
        if not windows:
            return report
        if len(windows) > self._options.max_rows:
            report.warnings.append(
                f"Looked for {self._options.max_rows} of {len(windows)} protocol rows with an "
                "estimated time; the others keep their estimate."
            )
        report.model_name = self._locator.model_name
        wanted = windows[: self._options.max_rows]
        if job.batches is not None and isinstance(self._locator, GeminiRowLocator):
            batch = _BatchSearch(self._ffmpeg, self._locator, job, report)
            found = batch.look(job.batches, rows, wanted, self._options.max_concurrency)
        else:
            found = self._look_one_by_one(rows, wanted, job, report)
        self._accept(rows, found, job.periods, report)
        report.timings_sec[TIMING_KEY] = round(time.monotonic() - started, _TIME_DECIMALS)
        return report

    def _look_one_by_one(
        self,
        rows: Sequence[PlacedRow],
        windows: Sequence[ClipWindow],
        job: RefinementJob,
        report: RefinementReport,
    ) -> list[_Found]:
        search = _Search(self._ffmpeg, self._locator, job, report)
        answers = ordered_parallel_map(
            lambda window: search.look(window, rows[window.position]),
            windows,
            self._options.max_concurrency,
            before_task=search.check_cancelled,
        )
        return [answer for answer in answers if answer is not None]

    def _accept(
        self,
        rows: list[PlacedRow],
        answers: Iterable[_Found],
        periods: MatchPeriods,
        report: RefinementReport,
    ) -> None:
        """Take the times that are certain enough, the most certain one first."""
        times = [
            (window, time_sec, sighting)
            for window, sighting in answers
            if (time_sec := self._time_of(window, sighting)) is not None
        ]
        spans = {span.period_number: span for span in periods.spans}
        changed: set[int] = set()
        for window, time_sec, sighting in sorted(times, key=lambda item: -item[2].confidence):
            row = rows[window.position].row
            if not _has_room(rows, window.position, time_sec, spans[row.period_number]):
                report.warnings.append(
                    f"Ignored {time_sec}s for protocol row {row.row_index + 1}: it leaves no room "
                    "for the other rows of the protocol."
                )
                continue
            box = normalize_bbox(sighting.actor_bbox_normalized)
            rows[window.position] = rows[window.position].retimed(time_sec, Placement.MATCHED, box)
            changed.add(row.period_number)
            report.refined_count += 1
        for period_number in changed:
            _settle_estimates(rows, spans[period_number])

    def _time_of(self, window: ClipWindow, sighting: RowSighting) -> float | None:
        """Return the time in the video, or ``None`` for an answer that is not good enough."""
        offset_sec = sighting.offset_sec
        if not sighting.found or offset_sec is None:
            return None
        is_certain = sighting.confidence >= self._options.min_confidence
        # A comparison with NaN is false.
        if not is_certain or not 0.0 <= offset_sec <= window.duration_sec:
            return None
        return round(window.start_sec + offset_sec, _TIME_DECIMALS)


class _Search:
    """The closer look at one match; it ends early when the model is unavailable."""

    def __init__(
        self,
        ffmpeg: FFmpegClient,
        locator: BaseRowLocator,
        job: RefinementJob,
        report: RefinementReport,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._locator = locator
        self._job = job
        self._report = report
        self._failures = 0
        self._is_over = threading.Event()
        self._lock = threading.Lock()

    def check_cancelled(self) -> None:
        """Raise :class:`FFmpegCancelledError` if the analysis was cancelled."""
        if self._job.cancel_event.is_set():
            raise FFmpegCancelledError("The analysis was cancelled.")

    def look(self, window: ClipWindow, placed: PlacedRow) -> _Found | None:
        """Watch the clip of a row; ``None`` after an error or when the search is over."""
        if self._is_over.is_set():
            return None
        try:
            sighting = self._locator.locate(
                self._cut(window),
                self._job.mezzanine_fps,
                build_row_prompt(placed, window),
                self._report.usages,
            )
        except FFmpegCancelledError:
            raise
        except GeminiCallBlockedError as exc:
            self._stop(f"Stopped looking for protocol rows ({exc.reason.value}).")
            return None
        except Exception as exc:
            self._note_failure(placed, self._locator.redact(str(exc)))
            return None
        return window, sighting

    def _cut(self, window: ClipWindow) -> bytes:
        path = self._job.cut(self._ffmpeg, window)
        try:
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)

    def _note_failure(self, placed: PlacedRow, reason: str) -> None:
        text = f"Could not look for protocol row {placed.row.row_index + 1}: {reason}"
        logger.warning("%s", text)
        with self._lock:
            self._report.warnings.append(text)
            self._failures += 1
            is_hopeless = self._failures >= _MAX_FAILURES
        if is_hopeless:
            self._stop(f"Stopped looking for protocol rows after {_MAX_FAILURES} failures.")

    def _stop(self, text: str) -> None:
        with self._lock:
            if self._is_over.is_set():
                return
            self._is_over.set()
            self._report.warnings.append(text)
        logger.warning("%s", text)


class _BatchSearch:
    """The closer look at one match with a single batch job. After any error the estimates stay."""

    def __init__(
        self,
        ffmpeg: FFmpegClient,
        locator: GeminiRowLocator,
        job: RefinementJob,
        report: RefinementReport,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._locator = locator
        self._job = job
        self._report = report
        self._questions: dict[str, tuple[ClipWindow, str]] = {}
        self._found: list[_Found] = []
        self._errors: list[str] = []

    def look(
        self,
        batches: StudioBatchSession,
        rows: Sequence[PlacedRow],
        windows: Sequence[ClipWindow],
        max_concurrency: int,
    ) -> list[_Found]:
        """Return what the model found in the clips of all rows."""
        for window in windows:
            placed = rows[window.position]
            prompt = build_row_prompt(placed, window)
            label = f"row-{placed.row.row_index + 1:04d}"
            key = item_key(label, window.start_sec, window.end_sec, prompt)
            self._questions[key] = (window, prompt)
        stage = BatchStage(
            REFINER_STAGE,
            self._locator.model_name,
            self._locator.resilience,
            {"thinkingLevel": self._locator.thinking_level, "fps": self._job.mezzanine_fps},
            build_concurrency=max_concurrency,
        )
        try:
            self._ask(batches, stage)
        except (FFmpegCancelledError, GeminiBatchCancelledError):
            raise
        except Exception as exc:
            self._errors.append(self._locator.redact(str(exc)))
        finally:
            shutil.rmtree(self._job.work_dir / _CLIPS_DIRNAME, ignore_errors=True)
        if self._errors:
            text = (
                f"The Gemini batch answered for {len(self._found)} of {len(windows)} protocol "
                f"rows: {self._errors[0]}"
            )
            logger.warning("%s", text)
            self._report.warnings.append(text)
        return self._found

    def _ask(self, batches: StudioBatchSession, stage: BatchStage) -> None:
        for answer in batches.run(stage, list(self._questions), self._build, self._parse):
            if answer.usage is not None:
                self._report.usages.append(answer.usage)
            if answer.value is not None:
                self._found.append((self._questions[answer.key][0], answer.value))
            elif answer.error is not None:
                self._errors.append(answer.error)

    def _build(self, key: str) -> BatchRequest:
        window, prompt = self._questions[key]
        clip = self._job.cut(self._ffmpeg, window)
        return self._locator.batch_request(key, clip, self._job.mezzanine_fps, prompt)

    def _parse(self, _key: str, response: Any) -> RowSighting:
        return self._locator.read_batch_answer(response)


# --------------------------------------------------------------------- where to look


def clip_windows(
    rows: Sequence[PlacedRow], periods: MatchPeriods, half_window_sec: float
) -> Iterator[ClipWindow]:
    """Return the clip of every row to look for.

    A clip never leaves the recording of its period, nor does it reach a neighbor whose time is
    known: whatever is found in it keeps the order of the protocol.

    Args:
        rows: Rows of the protocol in match order.
        periods: Periods that the video shows.
        half_window_sec: How far a clip reaches before and after the estimate.
    """
    for position, placed in enumerate(rows):
        span = periods.span(placed.row.period_number)
        if span is None or not _is_wanted(placed):
            continue
        estimate_sec = placed.video_time_sec or 0.0
        earliest_sec, latest_sec = order_bounds(rows, position)
        start_sec = max(estimate_sec - half_window_sec, span.start_sec, earliest_sec)
        end_sec = min(estimate_sec + half_window_sec, span.end_sec, latest_sec)
        if end_sec - start_sec >= _SHORTEST_CLIP_SEC:
            yield ClipWindow(
                position, round(start_sec, _TIME_DECIMALS), round(end_sec, _TIME_DECIMALS)
            )


def order_bounds(rows: Sequence[PlacedRow], position: int) -> tuple[float, float]:
    """Return the first and the last moment that keep a row between its known neighbors."""
    earliest_sec, latest_sec = -math.inf, math.inf
    row = rows[position].row
    for other_position, other in enumerate(rows):
        time_sec = other.video_time_sec
        is_neighbor = other_position != position and other.row.period_number == row.period_number
        if time_sec is None or not is_neighbor or _may_move(other):
            continue
        gap_sec = _shortest_gap(rows[position], other)
        if other_position < position:
            earliest_sec = max(earliest_sec, time_sec + gap_sec)
        else:
            latest_sec = min(latest_sec, time_sec - gap_sec)
    return earliest_sec, latest_sec


def _is_wanted(placed: PlacedRow) -> bool:
    """Tell whether a closer look may help; a row without a team never becomes an event."""
    return _may_move(placed) and placed.video_time_sec is not None and placed.cap_color is not None


def _may_move(placed: PlacedRow) -> bool:
    """Tell whether the time of a row is an estimate that this module may change."""
    return placed.placement == Placement.INTERPOLATED and placed.row.action_code in REFINED_CODES


def _shortest_gap(first: PlacedRow, second: PlacedRow) -> float:
    """Return the shortest time between two rows; those of one clean time may coincide."""
    clean_sec = first.row.normalized_match_time_sec
    is_same_moment = clean_sec is not None and clean_sec == second.row.normalized_match_time_sec
    return 0.0 if is_same_moment else _SHORTEST_GAP_SEC


@dataclass(frozen=True, slots=True)
class _Moment:
    """A row of a period, and the first or the last moment at which it can have happened."""

    placed: PlacedRow
    time_sec: float

    def next_for(self, later: PlacedRow) -> float:
        """Return the first moment for a later row."""
        return round(self.time_sec + _shortest_gap(self.placed, later), _TIME_DECIMALS)

    def last_for(self, earlier: PlacedRow) -> float:
        """Return the last moment for an earlier row."""
        return round(self.time_sec - _shortest_gap(self.placed, earlier), _TIME_DECIMALS)


def feasible_bounds(rows: Sequence[PlacedRow], span: PeriodSpan) -> dict[int, tuple[float, float]]:
    """Return when the rows of a period can have happened whose time is only estimated.

    Each one stays inside the recording of the period and between its known neighbors, and leaves
    room for the other estimates between them.

    Args:
        rows: Rows of the protocol in match order.
        span: Where the video shows the period.

    Returns:
        The first and the last moment of every estimate by its position. The first one is later
        than the last one if there is no room for the row.
    """
    shown = [
        position
        for position, placed in enumerate(rows)
        if placed.row.period_number == span.period_number and placed.video_time_sec is not None
    ]
    first: dict[int, _Moment] = {}
    for position in shown:
        placed = rows[position]
        limits = [max(0.0, span.start_sec), *(item.next_for(placed) for item in first.values())]
        first[position] = _Moment(placed, _time_or(placed, max(limits)))
    last: dict[int, _Moment] = {}
    for position in reversed(shown):
        placed = rows[position]
        limits = [span.end_sec, *(item.last_for(placed) for item in last.values())]
        last[position] = _Moment(placed, _time_or(placed, min(limits)))
    return {
        position: (first[position].time_sec, last[position].time_sec)
        for position in shown
        if _may_move(rows[position])
    }


def _time_or(placed: PlacedRow, limit_sec: float) -> float:
    """Return the known time of a row, or the limit for one whose time is only estimated."""
    if placed.video_time_sec is None or _may_move(placed):
        return limit_sec
    return placed.video_time_sec


def _has_room(rows: Sequence[PlacedRow], position: int, time_sec: float, span: PeriodSpan) -> bool:
    """Tell whether every estimate of a period still has a place if a row happened at a time."""
    bounds = feasible_bounds(rows, span)
    earliest_sec, latest_sec = bounds[position]
    # A row that stays within its own bounds never takes the room of another one.
    return earliest_sec <= time_sec <= latest_sec and all(
        first_sec <= last_sec for first_sec, last_sec in bounds.values()
    )


def _settle_estimates(rows: list[PlacedRow], span: PeriodSpan) -> None:
    """Move the estimates of a period to the right side of the rows just found.

    They are placed one after another, so that they also stay in order among themselves.
    """
    settled: list[_Moment] = []
    for position, (first_sec, last_sec) in feasible_bounds(rows, span).items():
        placed = rows[position]
        earliest_sec = max([first_sec, *(item.next_for(placed) for item in settled)])
        time_sec = min(max(placed.video_time_sec or 0.0, earliest_sec), last_sec)
        if time_sec != placed.video_time_sec:
            rows[position] = placed.retimed(time_sec, placed.placement)
        settled.append(_Moment(placed, time_sec))


# --------------------------------------------------------------------- what to ask


def _exclusion(player: str) -> str:
    return (
        f"The referee excludes {player}: a LONG whistle and an arm that points to the re-entry "
        "corner. Then this player swims to the re-entry area beside the goal line. Report the "
        "moment of the whistle, and the box of the excluded player."
    )


def _disqualification(player: str) -> str:
    return (
        f"The referee excludes {player} for the rest of the match, usually with a red card. "
        "Report the moment of the whistle, and the box of this player."
    )


def _penalty_foul(player: str) -> str:
    return (
        f"{player} commits a foul in front of the own goal, and the referee awards a penalty "
        "throw to the other team. Report the moment of the whistle for the foul, not of the "
        "throw, and the box of the player who fouled."
    )


def _missed_penalty(player: str) -> str:
    return (
        f"{player} takes a penalty throw that does NOT end in a goal. Report the moment when the "
        "ball leaves the hand, and the box of the shooter."
    )


_QUESTIONS: dict[str, Callable[[str], str]] = {
    _Code.EXCLUSION: _exclusion,
    _Code.PENALTY: _penalty_foul,
    _Code.UNREALIZED_PENALTY: _missed_penalty,
    **dict.fromkeys(DISQUALIFICATION_CODES, _disqualification),
}


def build_row_prompt(placed: PlacedRow, window: ClipWindow) -> str:
    """Build the question about one row.

    Args:
        placed: Row to look for, with its estimated time.
        window: Clip that the model sees.
    """
    row, color = placed.row, (placed.cap_color or "unknown").upper()
    if row.action_code == _Code.TIMEOUT:
        incident = (
            f"The team in {color} caps takes a timeout: a whistle, play stops and the players "
            "swim to their benches. Report the moment of the whistle, and null for the box."
        )
    else:
        cap = f" with cap number {row.cap_number}" if row.cap_number is not None else ""
        incident = _QUESTIONS[row.action_code](f"the player in a {color} cap{cap}")
    expected_sec = (placed.video_time_sec or window.start_sec) - window.start_sec
    return (
        "This clip shows a part of a water polo match, WHITE caps against BLUE (dark) caps; the "
        "goalkeepers of both teams wear RED caps. The official protocol of the match has this "
        f"incident:\n\n{incident}\n\n"
        "Find it with the picture AND the sound of the referee whistle.\n"
        f"- The clip is {window.duration_sec:.1f} seconds long. The incident is expected near "
        f"{expected_sec:.1f} seconds, but that is a rough estimate: watch the whole clip.\n"
        "- `offset_sec` counts in seconds from the START of this clip.\n"
        "- Set `found` to false when the clip does not clearly show this incident. An ordinary "
        "foul with a short whistle and a free throw is not it, and neither is an incident of the "
        "other team.\n"
        "- `confidence` from 0.0 to 1.0 tells how certain the incident AND its time are.\n"
        "- `actor_bbox_normalized` is `[x1, y1, x2, y2]` as fractions of the frame width and "
        "height at `offset_sec`, or null when the player cannot be seen.\n"
        "- `evidence` names in a few words what you saw and heard."
    )
