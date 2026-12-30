"""Reconciles Pass 1 time anchors to guarantee valid TTA normalization invariants."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_decisions import (
    AnchorDecisionKind,
    AnchorInput,
    AnchorReconciliationResult,
    classify_anchor_decisions,
    non_clock_stopping_reason,
)
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1ChunkResult, Pass1RawAnchor
from video_analyzer.pass1.period_segmenter import PeriodRules, provisional_period_numbers
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import StoppageClockRule


def _inherit_stoppage_reason(
    survivor: Pass1AnchorCandidate, absorbed: Pass1AnchorCandidate
) -> None:
    """Keep a known stoppage reason when ``absorbed`` merges into a survivor without one."""
    if survivor.stoppage_reason is None and absorbed.stoppage_reason is not None:
        survivor.stoppage_reason = absorbed.stoppage_reason


def _is_non_clock_stopping(raw: Pass1RawAnchor, rule: StoppageClockRule | None) -> bool:
    """True for a ``StoppageStart`` whose reported reason never stops the clock (#211).

    Fails open: without a rule, for other anchor types and for an unknown reason (pre-#211
    results) the anchor is kept.
    """
    return (
        rule is not None
        and TimeAnchorType(raw.type) == TimeAnchorType.STOPPAGE_START
        and raw.stoppage_reason is not None
        and not rule.stops_clock(raw.stoppage_reason)
    )


@dataclass(slots=True)
class _IndexedAnchor:
    chunk_index: int
    anchor: Pass1AnchorCandidate


@dataclass(slots=True)
class _MergedAnchorEntry:
    anchor: Pass1AnchorCandidate
    min_time_sec: float
    max_time_sec: float
    source_chunks: set[int] = field(default_factory=set)


@dataclass(slots=True)
class _StoppageInterval:
    start: Pass1AnchorCandidate
    end: Pass1AnchorCandidate
    source_chunks: set[int] = field(default_factory=set)
    # Endpoints of repeated observations folded into this interval by ``_dedupe_intervals``.
    absorbed: list[Pass1AnchorCandidate] = field(default_factory=list)

    @property
    def combined_confidence(self) -> float:
        return self.start.confidence + self.end.confidence


class AnchorReconciler:
    """Deduplicates and reconciles period and stoppage anchors across overlapping chunks."""

    def __init__(self, merge_window_sec: float = 3.0) -> None:
        self._merge_window_sec = merge_window_sec

    def reconcile(
        self,
        chunk_results: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
        total_duration_sec: float,
        min_confidence: float = 0.5,
        period_rules: PeriodRules | None = None,
        stoppage_clock_rule: StoppageClockRule | None = None,
    ) -> tuple[list[Pass1AnchorCandidate], list[str]]:
        """Deduplicate, enforce 1 PeriodStart + 1 PeriodEnd per period, and pair stoppages."""
        result = self.reconcile_detailed(
            chunk_results, total_duration_sec, min_confidence, period_rules, stoppage_clock_rule
        )
        return result.anchors, result.warnings

    def reconcile_detailed(
        self,
        chunk_results: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
        total_duration_sec: float,
        min_confidence: float = 0.5,
        period_rules: PeriodRules | None = None,
        stoppage_clock_rule: StoppageClockRule | None = None,
        period_label: int | None = None,
    ) -> AnchorReconciliationResult:
        """Like :meth:`reconcile`, additionally returning every input and its decision.

        Anchors are grouped into periods chronologically (raw period labels are ignored), so
        real boundaries carrying a wrong raw label are never collapsed into another period and
        stoppages are only discarded outside the period that is open at their time.

        Args:
            chunk_results: Chunk-relative Pass 1 results with their chunks.
            total_duration_sec: Video duration used to clamp absolute anchor times.
            min_confidence: Anchors below this confidence are ignored.
            period_rules: Period constraints of the match (defaults to 4 x 8-minute periods).
            stoppage_clock_rule: The sport's stoppage clock rule (#211). A ``StoppageStart``
                whose reported reason never stops the clock is ignored before pairing with
                ``STOPPAGE_REASON_NOT_CLOCK_STOPPING``; ``None`` disables the filter.
            period_label: Period that the warnings name, for a caller that passes the anchors of
                one known period; ``None`` names the chronological period.

        Returns:
            The reconciled anchors, warnings, inputs and one decision per input.
        """
        warnings: list[str] = []
        inputs = self._collect_inputs(
            chunk_results, total_duration_sec, min_confidence, warnings, stoppage_clock_rule
        )
        chunk_bounds = {chunk.index: (chunk.start_sec, chunk.end_sec) for chunk, _ in chunk_results}
        by_period = self._group_chronologically(inputs, period_rules or PeriodRules())

        by_period_reconciled: dict[int, list[Pass1AnchorCandidate]] = {}
        absorbed_into: dict[int, Pass1AnchorCandidate] = {}
        for period_num in sorted(by_period):
            period_anchors = self._reconcile_period(
                period_num=period_num if period_label is None else period_label,
                indexed_anchors=by_period[period_num],
                chunk_bounds=chunk_bounds,
                warnings=warnings,
                absorbed_into=absorbed_into,
            )
            if period_anchors:
                by_period_reconciled[period_num] = period_anchors

        reconciled: list[Pass1AnchorCandidate] = []
        for period_num in sorted(by_period_reconciled):
            reconciled.extend(by_period_reconciled[period_num])
        reconciled.sort(key=lambda a: (a.period_number, a.video_time_sec, a.type.value))
        return AnchorReconciliationResult(
            anchors=reconciled,
            warnings=warnings,
            inputs=inputs,
            decisions=classify_anchor_decisions(
                inputs, reconciled, self._merge_window_sec, absorbed_into
            ),
        )

    @staticmethod
    def _group_chronologically(
        inputs: Sequence[AnchorInput], rules: PeriodRules
    ) -> dict[int, list[_IndexedAnchor]]:
        """Group candidates by provisional chronological period and relabel them with it."""
        candidates = [item.candidate for item in inputs if item.candidate is not None]
        numbers = provisional_period_numbers(candidates, rules)
        by_period: dict[int, list[_IndexedAnchor]] = defaultdict(list)
        for item in inputs:
            if item.candidate is None:
                continue
            item.candidate.period_number = numbers[id(item.candidate)]
            by_period[item.candidate.period_number].append(
                _IndexedAnchor(chunk_index=item.chunk_index, anchor=item.candidate)
            )
        return by_period

    @staticmethod
    def _collect_inputs(
        chunk_results: Sequence[tuple[VideoChunk, Pass1ChunkResult]],
        total_duration_sec: float,
        min_confidence: float,
        warnings: list[str],
        stoppage_clock_rule: StoppageClockRule | None = None,
    ) -> list[AnchorInput]:
        """Convert raw anchors to absolute time; out-of-range, low-confidence and
        non-clock-stopping ones are marked as ignored."""
        inputs: list[AnchorInput] = []
        for chunk, result in chunk_results:
            for anchor_index, raw in enumerate(result.time_anchors):
                abs_time = round(
                    max(0.0, min(total_duration_sec, chunk.start_sec + raw.time_sec)), 3
                )
                item = AnchorInput(
                    input_id=len(inputs) + 1,
                    chunk_index=chunk.index,
                    anchor_index=anchor_index,
                    offset_sec=raw.time_sec,
                    video_time_sec=abs_time,
                    period_number=raw.period_number,
                    type=TimeAnchorType(raw.type),
                    confidence=raw.confidence,
                    evidence=raw.evidence,
                    stoppage_reason=raw.stoppage_reason,
                )
                inputs.append(item)
                item.ignored = AnchorReconciler._ignore_kind(
                    chunk, raw, item, min_confidence, stoppage_clock_rule, warnings
                )
                if item.ignored is not None:
                    continue
                item.candidate = Pass1AnchorCandidate(
                    video_time_sec=abs_time,
                    period_number=raw.period_number,
                    type=TimeAnchorType(raw.type),
                    confidence=raw.confidence,
                    needs_review=raw.confidence < 0.80,
                    evidence=raw.evidence,
                    stoppage_reason=raw.stoppage_reason,
                )
        return inputs

    @staticmethod
    def _ignore_kind(
        chunk: VideoChunk,
        raw: Pass1RawAnchor,
        item: AnchorInput,
        min_confidence: float,
        stoppage_clock_rule: StoppageClockRule | None,
        warnings: list[str],
    ) -> AnchorDecisionKind | None:
        """Why a raw anchor is ignored before reconciliation, or ``None`` when it is used."""
        chunk_duration = max(0.0, chunk.end_sec - chunk.start_sec)
        if raw.time_sec < 0.0 or raw.time_sec > chunk_duration + 1e-6:
            warnings.append(
                f"Ignored out-of-range Pass 1 anchor offset {raw.time_sec:.3f}s "
                f"in chunk {chunk.index} (valid range: 0.000s..{chunk_duration:.3f}s)."
            )
            return AnchorDecisionKind.IGNORED_OUT_OF_RANGE
        if raw.confidence < min_confidence:
            return AnchorDecisionKind.IGNORED_LOW_CONFIDENCE
        if _is_non_clock_stopping(raw, stoppage_clock_rule):
            warnings.append(
                f"Ignored Pass 1 StoppageStart at {item.video_time_sec}s in chunk {chunk.index}: "
                f"{non_clock_stopping_reason(raw.stoppage_reason)}."
            )
            return AnchorDecisionKind.IGNORED_NON_CLOCK_STOPPING
        return None

    def _reconcile_period(
        self,
        period_num: int,
        indexed_anchors: list[_IndexedAnchor],
        chunk_bounds: dict[int, tuple[float, float]],
        warnings: list[str],
        absorbed_into: dict[int, Pass1AnchorCandidate] | None = None,
    ) -> list[Pass1AnchorCandidate]:
        starts = self._dedupe_cross_chunk_anchors(
            [item for item in indexed_anchors if item.anchor.type == TimeAnchorType.PERIOD_START],
            chunk_bounds,
        )
        ends = self._dedupe_cross_chunk_anchors(
            [item for item in indexed_anchors if item.anchor.type == TimeAnchorType.PERIOD_END],
            chunk_bounds,
        )

        selected_start = min(starts, key=lambda a: a.video_time_sec) if starts else None
        if len(starts) > 1:
            warnings.append(
                f"Period {period_num}: collapsed {len(starts)} PeriodStart candidates to earliest."
            )

        selected_end = max(ends, key=lambda a: a.video_time_sec) if ends else None
        if len(ends) > 1:
            warnings.append(
                f"Period {period_num}: collapsed {len(ends)} PeriodEnd candidates to latest."
            )

        result: list[Pass1AnchorCandidate] = []
        if selected_start:
            result.append(selected_start)

        stoppage_items = [
            item
            for item in indexed_anchors
            if item.anchor.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
        ]
        paired_stoppages = self._reconcile_period_stoppages(
            period_num=period_num,
            stoppage_items=stoppage_items,
            keep_trailing_start=selected_end is None,
            chunk_bounds=chunk_bounds,
            warnings=warnings,
            absorbed_into=absorbed_into,
        )
        result.extend(paired_stoppages)

        if selected_end:
            result.append(selected_end)

        return result

    def _dedupe_cross_chunk_anchors(
        self,
        items: list[_IndexedAnchor],
        chunk_bounds: dict[int, tuple[float, float]],
        *,
        separator_times: Sequence[float] | None = None,
        separator_is_start: bool = True,
    ) -> list[Pass1AnchorCandidate]:
        ordered = sorted(items, key=lambda i: (i.anchor.video_time_sec, -i.anchor.confidence))
        merged: list[_MergedAnchorEntry] = []

        for item in ordered:
            target = self._find_anchor_merge_target(
                merged,
                item,
                chunk_bounds,
                separator_times=separator_times,
                separator_is_start=separator_is_start,
            )
            if target is None:
                merged.append(
                    _MergedAnchorEntry(
                        anchor=item.anchor,
                        min_time_sec=item.anchor.video_time_sec,
                        max_time_sec=item.anchor.video_time_sec,
                        source_chunks={item.chunk_index},
                    )
                )
                continue
            target.source_chunks.add(item.chunk_index)
            target.min_time_sec = min(target.min_time_sec, item.anchor.video_time_sec)
            target.max_time_sec = max(target.max_time_sec, item.anchor.video_time_sec)
            if item.anchor.confidence > target.anchor.confidence:
                _inherit_stoppage_reason(item.anchor, target.anchor)
                target.anchor = item.anchor
            else:
                _inherit_stoppage_reason(target.anchor, item.anchor)

        return [entry.anchor for entry in merged]

    def _find_anchor_merge_target(
        self,
        merged: list[_MergedAnchorEntry],
        item: _IndexedAnchor,
        chunk_bounds: dict[int, tuple[float, float]],
        *,
        separator_times: Sequence[float] | None = None,
        separator_is_start: bool = True,
    ) -> _MergedAnchorEntry | None:
        best_entry: _MergedAnchorEntry | None = None
        best_delta: float | None = None
        for entry in merged:
            if item.chunk_index in entry.source_chunks:
                continue
            delta = abs(item.anchor.video_time_sec - entry.anchor.video_time_sec)
            if delta > self._merge_window_sec:
                continue
            span_low = min(entry.min_time_sec, item.anchor.video_time_sec)
            span_high = max(entry.max_time_sec, item.anchor.video_time_sec)
            if self._has_separator(
                span_low,
                span_high,
                separator_times,
                is_start=separator_is_start,
            ):
                continue
            if not self._chunks_overlap_near_times(
                entry.source_chunks,
                item.chunk_index,
                [entry.anchor.video_time_sec, item.anchor.video_time_sec],
                chunk_bounds,
            ):
                continue
            if best_delta is None or delta < best_delta:
                best_entry = entry
                best_delta = delta
        return best_entry

    @staticmethod
    def _has_separator(
        t1: float,
        t2: float,
        separator_times: Sequence[float] | None,
        *,
        is_start: bool,
    ) -> bool:
        if not separator_times or t1 == t2:
            return False
        low, high = (t1, t2) if t1 < t2 else (t2, t1)
        if is_start:
            return any(low < sep <= high for sep in separator_times)
        return any(low <= sep < high for sep in separator_times)

    def _reconcile_period_stoppages(
        self,
        period_num: int,
        stoppage_items: list[_IndexedAnchor],
        keep_trailing_start: bool,
        chunk_bounds: dict[int, tuple[float, float]],
        warnings: list[str],
        absorbed_into: dict[int, Pass1AnchorCandidate] | None = None,
    ) -> list[Pass1AnchorCandidate]:
        """Pair, deduplicate and resolve the stoppage anchors of one period.

        ``absorbed_into`` (when given) receives, for every endpoint folded into a deduplicated
        interval, the surviving endpoint of the same type (keyed by the absorbed anchor's id).

        Stoppages are never discarded against these provisional period bounds: verification can
        still drop or move a boundary, so only chronological segmentation after verification
        discards stoppages that fall outside every final period.
        """

        by_chunk: dict[int, list[Pass1AnchorCandidate]] = defaultdict(list)
        raw_start_times: list[float] = []
        raw_end_times: list[float] = []
        for item in stoppage_items:
            by_chunk[item.chunk_index].append(item.anchor)
            if item.anchor.type == TimeAnchorType.STOPPAGE_START:
                raw_start_times.append(item.anchor.video_time_sec)
            elif item.anchor.type == TimeAnchorType.STOPPAGE_END:
                raw_end_times.append(item.anchor.video_time_sec)

        chunk_intervals: list[_StoppageInterval] = []
        unpaired_starts: list[_IndexedAnchor] = []
        unpaired_ends: list[_IndexedAnchor] = []

        for chunk_idx in sorted(by_chunk):
            intervals, left_starts, left_ends = self._pair_within_chunk(
                chunk_idx,
                by_chunk[chunk_idx],
                all_start_times=raw_start_times,
                all_end_times=raw_end_times,
            )
            chunk_intervals.extend(intervals)
            unpaired_starts.extend(left_starts)
            unpaired_ends.extend(left_ends)

        deduped_intervals = self._dedupe_intervals(chunk_intervals, chunk_bounds)
        if absorbed_into is not None:
            self._record_absorption(deduped_intervals, absorbed_into)
        resolved_intervals = self._select_non_overlapping_intervals(deduped_intervals)

        all_end_times = [
            *(item.anchor.video_time_sec for item in unpaired_ends),
            *(iv.end.video_time_sec for iv in resolved_intervals),
        ]
        all_start_times = [
            *(item.anchor.video_time_sec for item in unpaired_starts),
            *(iv.start.video_time_sec for iv in resolved_intervals),
        ]

        remaining_starts = self._filter_matched_endpoints(
            unpaired_starts,
            resolved_intervals,
            chunk_bounds,
            is_start=True,
            separator_times=all_end_times,
            absorbed_into=absorbed_into,
        )
        remaining_ends = self._filter_matched_endpoints(
            unpaired_ends,
            resolved_intervals,
            chunk_bounds,
            is_start=False,
            separator_times=all_start_times,
            absorbed_into=absorbed_into,
        )

        deduped_starts = self._dedupe_cross_chunk_anchors(
            remaining_starts,
            chunk_bounds,
            separator_times=all_end_times,
            separator_is_start=True,
        )
        deduped_ends = self._dedupe_cross_chunk_anchors(
            remaining_ends,
            chunk_bounds,
            separator_times=all_start_times,
            separator_is_start=False,
        )

        cross_chunk_intervals, trailing_starts = self._pair_cross_chunk_endpoints(
            period_num=period_num,
            starts=deduped_starts,
            ends=deduped_ends,
            existing_intervals=resolved_intervals,
            warnings=warnings,
            keep_trailing_start=keep_trailing_start,
        )
        all_intervals = sorted(
            [*resolved_intervals, *cross_chunk_intervals],
            key=lambda iv: (iv.start.video_time_sec, iv.end.video_time_sec),
        )
        self._flag_touching_stoppages(period_num, all_intervals, warnings)

        paired: list[Pass1AnchorCandidate] = []
        for iv in all_intervals:
            paired.append(iv.start)
            paired.append(iv.end)
        paired.extend(trailing_starts)
        return paired

    @staticmethod
    def _flag_touching_stoppages(
        period_num: int,
        intervals: list[_StoppageInterval],
        warnings: list[str],
    ) -> None:
        for prev_iv, curr_iv in zip(intervals, intervals[1:], strict=False):
            if curr_iv.start.video_time_sec == prev_iv.end.video_time_sec:
                prev_iv.end.needs_review = True
                curr_iv.start.needs_review = True
                warnings.append(
                    f"Period {period_num}: adjacent stoppages share boundary timestamp "
                    f"{curr_iv.start.video_time_sec}s; flagged for review."
                )

    @staticmethod
    def _interval_contains_split(
        start_time: float,
        end_time: float,
        all_start_times: Sequence[float],
        all_end_times: Sequence[float],
    ) -> bool:
        inner_ends = [e for e in all_end_times if start_time < e < end_time]
        if not inner_ends:
            return False
        earliest_inner_end = min(inner_ends)
        return any(earliest_inner_end <= s < end_time for s in all_start_times)

    @staticmethod
    def _pair_within_chunk(
        chunk_index: int,
        anchors: list[Pass1AnchorCandidate],
        all_start_times: Sequence[float] = (),
        all_end_times: Sequence[float] = (),
    ) -> tuple[list[_StoppageInterval], list[_IndexedAnchor], list[_IndexedAnchor]]:
        starts = sorted(
            (a for a in anchors if a.type == TimeAnchorType.STOPPAGE_START),
            key=lambda a: a.video_time_sec,
        )
        ends = sorted(
            (a for a in anchors if a.type == TimeAnchorType.STOPPAGE_END),
            key=lambda a: a.video_time_sec,
        )

        intervals: list[_StoppageInterval] = []
        unpaired_starts: list[_IndexedAnchor] = []
        used_ends: set[int] = set()
        end_idx = 0
        last_end_time = float("-inf")

        for start in starts:
            if start.video_time_sec < last_end_time:
                continue
            while end_idx < len(ends) and ends[end_idx].video_time_sec <= start.video_time_sec:
                end_idx += 1
            if end_idx >= len(ends):
                unpaired_starts.append(_IndexedAnchor(chunk_index=chunk_index, anchor=start))
                continue
            end = ends[end_idx]
            if AnchorReconciler._interval_contains_split(
                start.video_time_sec,
                end.video_time_sec,
                all_start_times,
                all_end_times,
            ):
                unpaired_starts.append(_IndexedAnchor(chunk_index=chunk_index, anchor=start))
                continue
            used_ends.add(end_idx)
            end_idx += 1
            last_end_time = end.video_time_sec
            intervals.append(_StoppageInterval(start=start, end=end, source_chunks={chunk_index}))

        unpaired_ends = [
            _IndexedAnchor(chunk_index=chunk_index, anchor=end)
            for idx, end in enumerate(ends)
            if idx not in used_ends
        ]
        return intervals, unpaired_starts, unpaired_ends

    def _dedupe_intervals(
        self,
        intervals: list[_StoppageInterval],
        chunk_bounds: dict[int, tuple[float, float]],
    ) -> list[_StoppageInterval]:
        ordered = sorted(
            intervals,
            key=lambda iv: (
                iv.start.video_time_sec,
                iv.end.video_time_sec,
                -iv.combined_confidence,
            ),
        )
        merged: list[_StoppageInterval] = []

        for iv in ordered:
            match_target = self._find_interval_merge_target(merged, iv, chunk_bounds)
            if match_target is None:
                merged.append(iv)
                continue
            match_target.source_chunks.update(iv.source_chunks)
            if iv.combined_confidence > match_target.combined_confidence:
                _inherit_stoppage_reason(iv.start, match_target.start)
                match_target.absorbed.extend((match_target.start, match_target.end))
                match_target.start = iv.start
                match_target.end = iv.end
            else:
                _inherit_stoppage_reason(match_target.start, iv.start)
                match_target.absorbed.extend((iv.start, iv.end))
            match_target.absorbed.extend(iv.absorbed)

        return merged

    @staticmethod
    def _record_absorption(
        intervals: list[_StoppageInterval],
        absorbed_into: dict[int, Pass1AnchorCandidate],
    ) -> None:
        """Map each absorbed endpoint to the surviving endpoint of the same type."""
        for iv in intervals:
            for anchor in iv.absorbed:
                is_start = anchor.type == TimeAnchorType.STOPPAGE_START
                absorbed_into[id(anchor)] = iv.start if is_start else iv.end

    def _find_interval_merge_target(
        self,
        merged: list[_StoppageInterval],
        candidate: _StoppageInterval,
        chunk_bounds: dict[int, tuple[float, float]],
    ) -> _StoppageInterval | None:
        best_target: _StoppageInterval | None = None
        best_dist: float | None = None
        cand_chunk = next(iter(candidate.source_chunks))

        for existing in merged:
            if cand_chunk in existing.source_chunks:
                continue
            start_delta = abs(candidate.start.video_time_sec - existing.start.video_time_sec)
            end_delta = abs(candidate.end.video_time_sec - existing.end.video_time_sec)
            if start_delta > self._merge_window_sec or end_delta > self._merge_window_sec:
                continue
            # Distinct stoppages are temporally disjoint; repeated observations overlap in time.
            overlap = min(candidate.end.video_time_sec, existing.end.video_time_sec) - max(
                candidate.start.video_time_sec, existing.start.video_time_sec
            )
            if overlap <= 0.0:
                continue
            if not self._chunks_overlap_near_times(
                existing.source_chunks,
                cand_chunk,
                [
                    existing.start.video_time_sec,
                    existing.end.video_time_sec,
                    candidate.start.video_time_sec,
                    candidate.end.video_time_sec,
                ],
                chunk_bounds,
            ):
                continue
            dist = start_delta + end_delta
            if best_dist is None or dist < best_dist:
                best_target = existing
                best_dist = dist

        return best_target

    @staticmethod
    def _select_non_overlapping_intervals(
        intervals: list[_StoppageInterval],
    ) -> list[_StoppageInterval]:
        ordered = sorted(
            intervals,
            key=lambda iv: (
                iv.start.video_time_sec,
                iv.end.video_time_sec,
                -iv.combined_confidence,
            ),
        )
        accepted: list[_StoppageInterval] = []
        for iv in ordered:
            if accepted and iv.start.video_time_sec < accepted[-1].end.video_time_sec:
                if iv.combined_confidence > accepted[-1].combined_confidence:
                    accepted[-1] = iv
                continue
            accepted.append(iv)
        return accepted

    def _filter_matched_endpoints(
        self,
        items: list[_IndexedAnchor],
        intervals: list[_StoppageInterval],
        chunk_bounds: dict[int, tuple[float, float]],
        *,
        is_start: bool,
        separator_times: Sequence[float],
        absorbed_into: dict[int, Pass1AnchorCandidate] | None,
    ) -> list[_IndexedAnchor]:
        """Drop unpaired endpoints that repeat an interval endpoint seen in another chunk.

        Each dropped endpoint is recorded in ``absorbed_into`` (when given) against the
        endpoint of the interval it matched.
        """
        remaining: list[_IndexedAnchor] = []
        for item in items:
            match = self._matching_interval(
                item, intervals, chunk_bounds, is_start=is_start, separator_times=separator_times
            )
            if match is None:
                remaining.append(item)
                continue
            survivor = match.start if is_start else match.end
            _inherit_stoppage_reason(survivor, item.anchor)
            if absorbed_into is not None:
                absorbed_into[id(item.anchor)] = survivor
        return remaining

    def _matching_interval(
        self,
        item: _IndexedAnchor,
        intervals: list[_StoppageInterval],
        chunk_bounds: dict[int, tuple[float, float]],
        *,
        is_start: bool,
        separator_times: Sequence[float] | None = None,
    ) -> _StoppageInterval | None:
        """Return the first interval whose endpoint ``item`` repeats, or ``None``."""
        for iv in intervals:
            if item.chunk_index in iv.source_chunks:
                continue
            ref = iv.start if is_start else iv.end
            if abs(item.anchor.video_time_sec - ref.video_time_sec) > self._merge_window_sec:
                continue
            if self._has_separator(
                item.anchor.video_time_sec,
                ref.video_time_sec,
                separator_times,
                is_start=is_start,
            ):
                continue
            if self._chunks_overlap_near_times(
                iv.source_chunks,
                item.chunk_index,
                [ref.video_time_sec, item.anchor.video_time_sec],
                chunk_bounds,
            ):
                return iv
        return None

    @staticmethod
    def _pair_cross_chunk_endpoints(
        period_num: int,
        starts: list[Pass1AnchorCandidate],
        ends: list[Pass1AnchorCandidate],
        existing_intervals: list[_StoppageInterval],
        warnings: list[str],
        keep_trailing_start: bool = False,
    ) -> tuple[list[_StoppageInterval], list[Pass1AnchorCandidate]]:
        """Pair leftover starts with later ends across chunks.

        An unpaired ``StoppageStart`` with no later end is dropped, except when the period has no
        ``PeriodEnd`` either (``keep_trailing_start``): the earliest such start is preserved and
        flagged for review because the stoppage may legitimately run to the end of the clip. A
        leftover start that precedes a later completed interval of the same period is never
        genuinely trailing, so it is dropped instead.
        """
        ordered_starts = sorted(starts, key=lambda a: a.video_time_sec)
        ordered_ends = sorted(ends, key=lambda a: a.video_time_sec)
        paired: list[_StoppageInterval] = []
        trailing: list[Pass1AnchorCandidate] = []
        end_idx = 0

        for start_anchor in ordered_starts:
            occupied = any(
                iv.start.video_time_sec <= start_anchor.video_time_sec < iv.end.video_time_sec
                for iv in [*existing_intervals, *paired]
            )
            if occupied:
                continue
            while (
                end_idx < len(ordered_ends)
                and ordered_ends[end_idx].video_time_sec <= start_anchor.video_time_sec
            ):
                end_idx += 1
            if end_idx >= len(ordered_ends):
                precedes_completed = any(
                    iv.start.video_time_sec > start_anchor.video_time_sec
                    for iv in [*existing_intervals, *paired]
                )
                AnchorReconciler._handle_trailing_start(
                    period_num,
                    start_anchor,
                    trailing,
                    warnings,
                    keep=keep_trailing_start and not precedes_completed,
                )
                continue
            end_anchor = ordered_ends[end_idx]
            conflicts = any(
                max(iv.start.video_time_sec, start_anchor.video_time_sec)
                < min(iv.end.video_time_sec, end_anchor.video_time_sec)
                for iv in [*existing_intervals, *paired]
            )
            if conflicts:
                warnings.append(
                    f"Period {period_num}: dropped unpaired StoppageStart "
                    f"at {start_anchor.video_time_sec}s."
                )
                continue
            end_idx += 1
            paired.append(_StoppageInterval(start=start_anchor, end=end_anchor))

        return paired, trailing

    @staticmethod
    def _handle_trailing_start(
        period_num: int,
        start_anchor: Pass1AnchorCandidate,
        trailing: list[Pass1AnchorCandidate],
        warnings: list[str],
        *,
        keep: bool,
    ) -> None:
        if keep and not trailing:
            start_anchor.needs_review = True
            trailing.append(start_anchor)
            warnings.append(
                f"Period {period_num}: kept trailing unpaired StoppageStart at "
                f"{start_anchor.video_time_sec}s (no later StoppageEnd or PeriodEnd); "
                "flagged for review."
            )
            return
        warnings.append(
            f"Period {period_num}: dropped unpaired StoppageStart "
            f"at {start_anchor.video_time_sec}s."
        )

    def _chunks_overlap_near_times(
        self,
        existing_chunks: set[int],
        candidate_chunk: int,
        times_sec: list[float],
        chunk_bounds: dict[int, tuple[float, float]],
    ) -> bool:
        c_bounds = chunk_bounds.get(candidate_chunk)
        if c_bounds is None:
            return True
        c_start, c_end = c_bounds
        for src_chunk in existing_chunks:
            s_bounds = chunk_bounds.get(src_chunk)
            if s_bounds is None:
                continue
            overlap_start = max(c_start, s_bounds[0])
            overlap_end = min(c_end, s_bounds[1])
            if overlap_start >= overlap_end:
                continue
            low = overlap_start - self._merge_window_sec
            high = overlap_end + self._merge_window_sec
            if all(low <= t <= high for t in times_sec):
                return True
        return False
