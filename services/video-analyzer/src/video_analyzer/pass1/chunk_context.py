"""Per-chunk Pass 1 prompt context (#182): expected period and the hinted match orientation.

Gemini used to see every chunk in isolation, without its place in the match. The prompt now
states the chunk's absolute time range, the period it is expected to start in and, when the
runtime hint fixes it, the goal the tracked team defends in every period.

The expected period comes from the #175 chronological segmentation of the anchors that earlier
chunks reported. Chunks run in parallel, so chunk ``i`` only sees the chunks that were complete
when it was scheduled (``0 .. i - lag``); the prompt then says how far the earlier chunks reach,
and a period that may have started in between is reported as "this period or a later one".

The sprint line-up orientation (#176) is resolved only after Pass 1, so only the runtime hint can
be stated in a Pass 1 prompt.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler
from video_analyzer.pass1.chunk_time import normalize_chunk_result
from video_analyzer.pass1.models import GoalSide, Pass1ChunkResult
from video_analyzer.pass1.period_segmenter import PeriodRules, PeriodSegmenter, SegmentedPeriod
from video_analyzer.sport.context import AnalysisContext

_SIDES: tuple[GoalSide, GoalSide] = ("left", "right")


@dataclass(frozen=True, slots=True)
class ChunkPeriodHint:
    """The period earlier chunks place a chunk in.

    Attributes:
        period_number: Period of the latest observed ``PeriodStart`` at or before the chunk
            start (or before ``known_until_sec`` when the earlier chunks end before it).
        known_until_sec: Absolute time up to which earlier chunks were analysed.
    """

    period_number: int
    known_until_sec: float

    def is_exact_for(self, chunk: VideoChunk) -> bool:
        """True when the earlier chunks reach the start of ``chunk`` (no gap in between)."""
        return self.known_until_sec >= chunk.start_sec


@dataclass(frozen=True, slots=True)
class Pass1ChunkContext:
    """What the pipeline knows about one chunk before analysing it."""

    period: ChunkPeriodHint | None = None


class ChunkPeriodEstimator:
    """Estimates the period a chunk starts in from the anchors of earlier chunks."""

    def __init__(
        self,
        rules: PeriodRules,
        total_duration_sec: float,
        reconciler: AnchorReconciler | None = None,
    ) -> None:
        self._rules = rules
        self._total_duration_sec = total_duration_sec
        self._reconciler = reconciler or AnchorReconciler()

    def context_for(
        self,
        chunk: VideoChunk,
        earlier: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
    ) -> Pass1ChunkContext:
        """Context of ``chunk`` given the completed ``earlier`` chunk results."""
        return Pass1ChunkContext(period=self.estimate(chunk, earlier))

    def estimate(
        self,
        chunk: VideoChunk,
        earlier: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
    ) -> ChunkPeriodHint | None:
        """The expected period of ``chunk``, or ``None`` when no earlier start is known."""
        if not earlier:
            return None
        normalized = [(item, normalize_chunk_result(item, result)[0]) for item, result in earlier]
        anchors = self._reconciler.reconcile_detailed(
            chunk_results=normalized,
            total_duration_sec=self._total_duration_sec,
            period_rules=self._rules,
        ).anchors
        periods = (
            PeriodSegmenter(self._rules).segment(anchors, [], self._total_duration_sec).periods
        )
        known_until = max(item.end_sec for item, _ in earlier)
        number = _observed_period_at(periods, min(chunk.start_sec, known_until))
        return None if number is None else ChunkPeriodHint(number, known_until)


def _observed_period_at(periods: Sequence[SegmentedPeriod], time_sec: float) -> int | None:
    """Period of the latest observed (never inferred) start at or before ``time_sec``."""
    number: int | None = None
    for period in periods:
        if not period.start_inferred and period.start.video_time_sec <= time_sec:
            number = period.period_number
    return number


def hinted_defended_sides(context: AnalysisContext) -> dict[int, GoalSide] | None:
    """Defended goal per period from the runtime orientation hint, or ``None`` without a hint.

    Periods after the profile's end-swap period use the goal opposite to period 1.
    """
    normalized = (context.hints.period1_defended_side or "").strip().casefold()
    period1 = next((side for side in _SIDES if side == normalized), None)
    if period1 is None:
        return None
    swap = context.profile.ends_swap_after_period
    other: GoalSide = _SIDES[1] if period1 == _SIDES[0] else _SIDES[0]
    periods = range(1, context.snapshot.sport_configuration.periods_count + 1)
    return {number: other if swap is not None and number > swap else period1 for number in periods}
