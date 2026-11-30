"""Per-anchor decisions of the anchor reconciler, recorded for replayable debug artifacts.

The reconciler itself stays decision-agnostic: it only returns the reconciled anchors. The
decision of every input anchor is derived afterwards from object identity (reconciled anchors
are the very objects created for the inputs) plus the period bounds of the output, so recording
decisions can never change reconciliation results.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType

_PERIOD_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END}
)


class AnchorDecisionKind(StrEnum):
    """What the reconciler did with one input anchor."""

    KEPT = "kept"
    PAIRED = "paired"
    COLLAPSED = "collapsed"
    IGNORED_OUT_OF_BOUNDS = "ignored_out_of_bounds"
    IGNORED_OUT_OF_RANGE = "ignored_out_of_range"
    IGNORED_LOW_CONFIDENCE = "ignored_low_confidence"
    ORPHANED = "orphaned"


@dataclass(slots=True)
class AnchorInput:
    """One raw Pass 1 anchor as seen by the reconciler.

    ``candidate`` is ``None`` when the anchor was ignored before reconciliation (out-of-range
    offset or low confidence); ``ignored`` then names the reason.
    """

    input_id: int
    chunk_index: int
    anchor_index: int
    offset_sec: float
    video_time_sec: float
    period_number: int
    type: TimeAnchorType
    confidence: float
    evidence: str | None
    candidate: Pass1AnchorCandidate | None = None
    ignored: AnchorDecisionKind | None = None


@dataclass(frozen=True, slots=True)
class AnchorDecision:
    """Decision for one input anchor; ``output_index`` points into the reconciled list."""

    input_id: int
    kind: AnchorDecisionKind
    reason: str
    output_index: int | None = None


@dataclass(slots=True)
class AnchorReconciliationResult:
    """Reconciled anchors plus the inputs and per-input decisions behind them."""

    anchors: list[Pass1AnchorCandidate]
    warnings: list[str]
    inputs: list[AnchorInput] = field(default_factory=list)
    decisions: list[AnchorDecision] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _PeriodBounds:
    lower: float
    upper: float

    def contains(self, time_sec: float) -> bool:
        return self.lower < time_sec < self.upper


def classify_anchor_decisions(
    inputs: Sequence[AnchorInput],
    reconciled: Sequence[Pass1AnchorCandidate],
    merge_window_sec: float,
    absorbed_into: Mapping[int, Pass1AnchorCandidate] | None = None,
) -> list[AnchorDecision]:
    """Return one decision per input anchor, in input order.

    Args:
        inputs: Every raw anchor the reconciler received.
        reconciled: The reconciler output (same objects as ``inputs[*].candidate``).
        merge_window_sec: The reconciler's merge window, used to attribute dropped stoppage
            endpoints to a nearby kept anchor of the same type when no membership is recorded.
        absorbed_into: Recorded stoppage membership (absorbed anchor id to the endpoint that
            absorbed it, from interval deduplication or unpaired-endpoint filtering). When an
            entry exists it is authoritative; proximity is used only for anchors without one.
    """
    output_index = {id(anchor): index for index, anchor in enumerate(reconciled)}
    absorbed = absorbed_into or {}
    return [
        _classify(item, reconciled, output_index, merge_window_sec, absorbed) for item in inputs
    ]


def _classify(
    item: AnchorInput,
    reconciled: Sequence[Pass1AnchorCandidate],
    output_index: dict[int, int],
    merge_window_sec: float,
    absorbed_into: Mapping[int, Pass1AnchorCandidate],
) -> AnchorDecision:
    if item.ignored is not None or item.candidate is None:
        return _ignored_decision(item)
    index = output_index.get(id(item.candidate))
    if index is not None:
        return _retained_decision(item, reconciled, index)
    if item.type in _PERIOD_TYPES:
        return _collapsed_period_boundary(item, reconciled, output_index)
    return _dropped_stoppage(item, reconciled, output_index, merge_window_sec, absorbed_into)


def _ignored_decision(item: AnchorInput) -> AnchorDecision:
    kind = item.ignored or AnchorDecisionKind.IGNORED_OUT_OF_RANGE
    if kind == AnchorDecisionKind.IGNORED_LOW_CONFIDENCE:
        reason = f"confidence {item.confidence:.3f} below the reconciler minimum"
    else:
        reason = f"chunk offset {item.offset_sec:.3f}s outside the chunk duration"
    return AnchorDecision(input_id=item.input_id, kind=kind, reason=reason)


def _retained_decision(
    item: AnchorInput, reconciled: Sequence[Pass1AnchorCandidate], index: int
) -> AnchorDecision:
    if item.type in _PERIOD_TYPES:
        return AnchorDecision(item.input_id, AnchorDecisionKind.KEPT, "selected boundary", index)
    if item.type == TimeAnchorType.STOPPAGE_START and not _has_later_end(item, reconciled):
        return AnchorDecision(
            item.input_id,
            AnchorDecisionKind.KEPT,
            "trailing StoppageStart kept without a later StoppageEnd",
            index,
        )
    return AnchorDecision(item.input_id, AnchorDecisionKind.PAIRED, "part of a stoppage", index)


def _has_later_end(item: AnchorInput, reconciled: Sequence[Pass1AnchorCandidate]) -> bool:
    return any(
        anchor.type == TimeAnchorType.STOPPAGE_END
        and anchor.period_number == _period_of(item)
        and anchor.video_time_sec > item.video_time_sec
        for anchor in reconciled
    )


def _collapsed_period_boundary(
    item: AnchorInput,
    reconciled: Sequence[Pass1AnchorCandidate],
    output_index: dict[int, int],
) -> AnchorDecision:
    selected = _find_same_type(item, reconciled)
    if selected is None:
        return AnchorDecision(item.input_id, AnchorDecisionKind.ORPHANED, "no boundary selected")
    rule = "earliest" if item.type == TimeAnchorType.PERIOD_START else "latest"
    return AnchorDecision(
        item.input_id,
        AnchorDecisionKind.COLLAPSED,
        f"collapsed into {item.type.value} at {selected.video_time_sec}s ({rule} kept)",
        output_index[id(selected)],
    )


def _dropped_stoppage(
    item: AnchorInput,
    reconciled: Sequence[Pass1AnchorCandidate],
    output_index: dict[int, int],
    merge_window_sec: float,
    absorbed_into: Mapping[int, Pass1AnchorCandidate],
) -> AnchorDecision:
    period = _period_of(item)
    bounds = _period_bounds(period, reconciled)
    if not bounds.contains(item.video_time_sec):
        return AnchorDecision(
            item.input_id,
            AnchorDecisionKind.IGNORED_OUT_OF_BOUNDS,
            f"outside period {period} bounds "
            f"({_format_bound(bounds.lower)}s..{_format_bound(bounds.upper)}s)",
        )
    survivor = absorbed_into.get(id(item.candidate))
    if survivor is not None:
        return _absorbed_stoppage(item, survivor, output_index)
    nearby = _find_same_type(item, reconciled, max_delta_sec=merge_window_sec)
    if nearby is not None:
        return AnchorDecision(
            item.input_id,
            AnchorDecisionKind.COLLAPSED,
            f"merged into {item.type.value} at {nearby.video_time_sec}s",
            output_index[id(nearby)],
        )
    return AnchorDecision(
        item.input_id,
        AnchorDecisionKind.ORPHANED,
        "unpaired or overlapping stoppage endpoint dropped",
    )


def _absorbed_stoppage(
    item: AnchorInput, survivor: Pass1AnchorCandidate, output_index: dict[int, int]
) -> AnchorDecision:
    """Attribute a stoppage endpoint to the recorded survivor that absorbed it.

    A survivor that was itself removed later (for example by overlap selection) is reported as
    such: the endpoint is never re-attached to an unrelated nearby anchor.
    """
    merged = f"merged into {item.type.value} at {survivor.video_time_sec}s"
    index = output_index.get(id(survivor))
    if index is None:
        return AnchorDecision(
            item.input_id, AnchorDecisionKind.ORPHANED, f"{merged}, which was later discarded"
        )
    return AnchorDecision(item.input_id, AnchorDecisionKind.COLLAPSED, merged, index)


def _find_same_type(
    item: AnchorInput,
    reconciled: Sequence[Pass1AnchorCandidate],
    max_delta_sec: float = math.inf,
) -> Pass1AnchorCandidate | None:
    matches = [
        anchor
        for anchor in reconciled
        if anchor.type == item.type
        and anchor.period_number == _period_of(item)
        and abs(anchor.video_time_sec - item.video_time_sec) <= max_delta_sec
    ]
    return min(matches, key=lambda a: abs(a.video_time_sec - item.video_time_sec), default=None)


def _period_of(item: AnchorInput) -> int:
    """Chronological period the reconciler grouped ``item`` into (raw label as fallback)."""
    return item.candidate.period_number if item.candidate is not None else item.period_number


def _period_bounds(period_number: int, reconciled: Sequence[Pass1AnchorCandidate]) -> _PeriodBounds:
    """Mirror the reconciler's stoppage bounds: selected PeriodStart/PeriodEnd, else open."""
    lower, upper = 0.0, math.inf
    for anchor in reconciled:
        if anchor.period_number != period_number:
            continue
        if anchor.type == TimeAnchorType.PERIOD_START:
            lower = anchor.video_time_sec
        elif anchor.type == TimeAnchorType.PERIOD_END:
            upper = anchor.video_time_sec
    return _PeriodBounds(lower=lower, upper=upper)


def _format_bound(value: float) -> str:
    return "inf" if math.isinf(value) else f"{value:g}"
