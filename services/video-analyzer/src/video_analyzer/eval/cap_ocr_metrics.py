"""Per-sheet rows and per-variant metrics of the cap-OCR benchmark (#209).

Every labelled sheet is scored against the cap number *visible* on it, not against the event's
ground truth, so a Pass 2 crop of the wrong player does not penalise the OCR. The key metric is
the confident-wrong rate: a prediction with confidence >= ``CONFIDENT_THRESHOLD`` that differs
from the visible cap (a misread on a readable sheet, or any number on an unreadable one).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from video_analyzer.eval.cap_ocr_labels import UNREADABLE, VisibleCap
from video_analyzer.pass2.color_constants import colors_match

CONFIDENT_THRESHOLD: Final = 0.8
UNKNOWN_COLOR: Final = "unknown"
OUTCOME_CORRECT: Final = "correct"
OUTCOME_WRONG: Final = "wrong"
OUTCOME_ABSTAINED: Final = "abstained"
OUTCOME_HALLUCINATED: Final = "hallucinated"
OUTCOME_ERROR: Final = "error"
CALIBRATION_BINS: Final[tuple[tuple[float, float], ...]] = (
    (0.0, 0.5),
    (0.5, 0.7),
    (0.7, 0.8),
    (0.8, 0.9),
    (0.9, 1.0),
)
"""Half-open ``[low, high)`` bins; the last one also includes ``1.0``."""
_RATE_DIGITS: Final = 4


@dataclass(frozen=True, slots=True)
class SheetRow:
    """Outcome of one labelled sheet under one variant."""

    sheet: str
    event_index: int
    visible_cap: VisibleCap
    label_cap_color: str | None
    predicted_cap: int | None = None
    confidence: float = 0.0
    observed_cap_color: str | None = None
    outcome: str = OUTCOME_ERROR
    skipped_by_filter: bool = False
    cost_usd: float = 0.0
    error: str | None = None

    @property
    def is_scored(self) -> bool:
        """True when the sheet produced a prediction or an abstention (not an error)."""
        return self.outcome != OUTCOME_ERROR

    @property
    def is_readable(self) -> bool:
        """True when the sheet is labelled with a cap number."""
        return isinstance(self.visible_cap, int)

    @property
    def is_confident(self) -> bool:
        """True for a non-null prediction at or above the confidence threshold."""
        return self.predicted_cap is not None and self.confidence >= CONFIDENT_THRESHOLD

    @property
    def is_confident_wrong(self) -> bool:
        """True for a confident prediction that differs from the visible cap."""
        return self.is_confident and self.predicted_cap != self.visible_cap

    def to_dict(self) -> dict[str, Any]:
        """JSON form of the row."""
        return {
            "sheet": self.sheet,
            "eventIndex": self.event_index,
            "visibleCap": self.visible_cap,
            "labelCapColor": self.label_cap_color,
            "predictedCap": self.predicted_cap,
            "confidence": round(self.confidence, _RATE_DIGITS),
            "observedCapColor": self.observed_cap_color,
            "outcome": self.outcome,
            "skippedByFilter": self.skipped_by_filter,
            "costUsd": round(self.cost_usd, 6),
            "error": self.error,
        }


def classify_outcome(visible_cap: VisibleCap, predicted: int | None) -> str:
    """Outcome of one prediction against the visible cap of its sheet."""
    if visible_cap == UNREADABLE:
        return OUTCOME_ABSTAINED if predicted is None else OUTCOME_HALLUCINATED
    if predicted is None:
        return OUTCOME_ABSTAINED
    return OUTCOME_CORRECT if predicted == visible_cap else OUTCOME_WRONG


def _rate(numerator: int, denominator: int) -> float | None:
    """``numerator / denominator`` rounded, or ``None`` when there is nothing to divide by."""
    if denominator == 0:
        return None
    return round(numerator / denominator, _RATE_DIGITS)


def _count(rows: Iterable[SheetRow], outcome: str) -> int:
    return sum(1 for row in rows if row.outcome == outcome)


def _readable_metrics(scored: list[SheetRow]) -> dict[str, Any]:
    readable = [row for row in scored if row.is_readable]
    correct = _count(readable, OUTCOME_CORRECT)
    return {
        "readableSheets": len(readable),
        "readableCorrect": correct,
        "readableWrong": _count(readable, OUTCOME_WRONG),
        "readableAbstained": _count(readable, OUTCOME_ABSTAINED),
        "readableAccuracy": _rate(correct, len(readable)),
    }


def _unreadable_metrics(scored: list[SheetRow]) -> dict[str, Any]:
    unreadable = [row for row in scored if row.visible_cap == UNREADABLE]
    abstained = _count(unreadable, OUTCOME_ABSTAINED)
    return {
        "unreadableSheets": len(unreadable),
        "unreadableAbstained": abstained,
        "unreadableHallucinated": _count(unreadable, OUTCOME_HALLUCINATED),
        "unreadableAbstentionRate": _rate(abstained, len(unreadable)),
    }


def _confident_metrics(scored: list[SheetRow]) -> dict[str, Any]:
    confident = sum(1 for row in scored if row.is_confident)
    confident_wrong = sum(1 for row in scored if row.is_confident_wrong)
    return {
        "confidentPredictionCount": confident,
        "confidentWrongCount": confident_wrong,
        "confidentWrongRate": _rate(confident_wrong, len(scored)),
        "confidentWrongAmongConfidentRate": _rate(confident_wrong, confident),
    }


def _color_metrics(scored: list[SheetRow]) -> dict[str, Any]:
    comparable = [
        row
        for row in scored
        if row.label_cap_color not in (None, UNKNOWN_COLOR) and row.observed_cap_color
    ]
    matching = sum(
        1 for row in comparable if colors_match(row.observed_cap_color, row.label_cap_color)
    )
    return {
        "capColorEvaluated": len(comparable),
        "capColorAccuracy": _rate(matching, len(comparable)),
    }


def _bin_label(low: float, high: float, *, closed: bool) -> str:
    return f"[{low:.1f}, {high:.1f}{']' if closed else ')'}"


def _in_bin(confidence: float, low: float, high: float, *, closed: bool) -> bool:
    return low <= confidence < high or (closed and confidence == high)


def _calibration_bin(rows: list[SheetRow], low: float, high: float, *, closed: bool) -> dict:
    members = [r for r in rows if _in_bin(r.confidence, low, high, closed=closed)]
    correct = sum(1 for row in members if row.predicted_cap == row.visible_cap)
    mean = sum(row.confidence for row in members) / len(members) if members else None
    return {
        "bin": _bin_label(low, high, closed=closed),
        "count": len(members),
        "correct": correct,
        "wrong": len(members) - correct,
        "accuracy": _rate(correct, len(members)),
        "meanConfidence": None if mean is None else round(mean, _RATE_DIGITS),
    }


def calibration_table(scored: list[SheetRow]) -> list[dict[str, Any]]:
    """Accuracy per fixed confidence bin, over the non-null predictions only."""
    predicted = [row for row in scored if row.predicted_cap is not None]
    last = len(CALIBRATION_BINS) - 1
    return [
        _calibration_bin(predicted, low, high, closed=index == last)
        for index, (low, high) in enumerate(CALIBRATION_BINS)
    ]


def compute_metrics(rows: list[SheetRow]) -> dict[str, Any]:
    """Accuracy, abstention, confident-wrong, color and calibration metrics of one variant."""
    scored = [row for row in rows if row.is_scored]
    return {
        "scoredSheets": len(scored),
        "errorCount": len(rows) - len(scored),
        "skippedByFilter": sum(1 for row in rows if row.skipped_by_filter),
        **_readable_metrics(scored),
        **_unreadable_metrics(scored),
        **_confident_metrics(scored),
        **_color_metrics(scored),
        "calibration": calibration_table(scored),
    }


def format_rate(value: float | None) -> str:
    """A rate as a percentage, ``-`` when undefined."""
    return "-" if value is None else f"{value * 100:.1f}%"
