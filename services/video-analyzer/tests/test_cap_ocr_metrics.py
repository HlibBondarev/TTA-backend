"""Scoring against visible-cap labels, confident-wrong rate, color accuracy and calibration."""

from __future__ import annotations

import pytest

from video_analyzer.eval.cap_ocr_labels import UNREADABLE, VisibleCap
from video_analyzer.eval.cap_ocr_metrics import (
    OUTCOME_ABSTAINED,
    OUTCOME_CORRECT,
    OUTCOME_ERROR,
    OUTCOME_HALLUCINATED,
    OUTCOME_WRONG,
    SheetRow,
    calibration_table,
    classify_outcome,
    compute_metrics,
)


def _row(
    visible: VisibleCap,
    predicted: int | None,
    confidence: float = 0.9,
    *,
    label_color: str | None = None,
    observed_color: str | None = None,
    skipped: bool = False,
    index: int = 1,
) -> SheetRow:
    return SheetRow(
        sheet=f"event_{index:03d}_crops.jpg",
        event_index=index,
        visible_cap=visible,
        label_cap_color=label_color,
        predicted_cap=predicted,
        confidence=confidence,
        observed_cap_color=observed_color,
        outcome=classify_outcome(visible, predicted),
        skipped_by_filter=skipped,
    )


@pytest.mark.parametrize(
    ("visible", "predicted", "expected"),
    [
        (6, 6, OUTCOME_CORRECT),
        (6, 8, OUTCOME_WRONG),
        (6, None, OUTCOME_ABSTAINED),
        (UNREADABLE, None, OUTCOME_ABSTAINED),
        (UNREADABLE, 4, OUTCOME_HALLUCINATED),
    ],
)
def test_classify_outcome(visible: VisibleCap, predicted: int | None, expected: str) -> None:
    assert classify_outcome(visible, predicted) == expected


def test_readable_sheet_metrics_count_correct_wrong_and_abstained() -> None:
    rows = [
        _row(6, 6, index=1),
        _row(11, 12, index=2),
        _row(14, 4, 0.5, index=3),
        _row(2, None, 0.0, index=4),
    ]

    metrics = compute_metrics(rows)

    assert metrics["scoredSheets"] == 4
    assert metrics["readableSheets"] == 4
    assert metrics["readableCorrect"] == 1
    assert metrics["readableWrong"] == 2
    assert metrics["readableAbstained"] == 1
    assert metrics["readableAccuracy"] == 0.25
    assert metrics["unreadableSheets"] == 0
    assert metrics["unreadableAbstentionRate"] is None


def test_unreadable_sheets_split_into_abstained_and_hallucinated() -> None:
    rows = [
        _row(UNREADABLE, None, 0.0, index=1),
        _row(UNREADABLE, None, 0.0, index=2),
        _row(UNREADABLE, 4, 0.8, index=3),
        _row(6, 6, index=4),
    ]

    metrics = compute_metrics(rows)

    assert metrics["unreadableSheets"] == 3
    assert metrics["unreadableAbstained"] == 2
    assert metrics["unreadableHallucinated"] == 1
    assert metrics["unreadableAbstentionRate"] == pytest.approx(2 / 3, abs=1e-4)
    assert metrics["readableSheets"] == 1


def test_confident_wrong_covers_misreads_and_hallucinations_at_the_threshold() -> None:
    rows = [
        _row(11, 12, 0.90, index=1),  # confident misread
        _row(UNREADABLE, 4, 0.80, index=2),  # confident hallucination (threshold is inclusive)
        _row(6, 8, 0.79, index=3),  # wrong but below the threshold
        _row(6, 6, 0.95, index=4),  # confident and right
        _row(3, None, 0.0, index=5),  # abstained
    ]

    metrics = compute_metrics(rows)

    assert metrics["confidentWrongCount"] == 2
    assert metrics["confidentPredictionCount"] == 3
    assert metrics["confidentWrongRate"] == pytest.approx(2 / 5)
    assert metrics["confidentWrongAmongConfidentRate"] == pytest.approx(2 / 3, abs=1e-4)


def test_an_abstention_is_never_a_confident_wrong_even_with_a_high_confidence() -> None:
    metrics = compute_metrics([_row(6, None, 0.99)])

    assert metrics["confidentWrongCount"] == 0
    assert metrics["confidentPredictionCount"] == 0
    assert metrics["confidentWrongAmongConfidentRate"] is None


def test_error_rows_are_counted_but_never_scored() -> None:
    error = SheetRow(
        sheet="event_009_crops.jpg", event_index=9, visible_cap=6, label_cap_color=None
    )

    metrics = compute_metrics([_row(6, 6), error])

    assert error.outcome == OUTCOME_ERROR
    assert metrics["scoredSheets"] == 1
    assert metrics["errorCount"] == 1
    assert metrics["readableAccuracy"] == 1.0


def test_skipped_by_filter_rows_are_scored_as_abstentions() -> None:
    rows = [
        _row(6, None, 0.0, skipped=True, index=1),
        _row(UNREADABLE, None, 0.0, skipped=True, index=2),
    ]

    metrics = compute_metrics(rows)

    assert metrics["skippedByFilter"] == 2
    assert metrics["scoredSheets"] == 2
    assert metrics["readableAbstained"] == 1
    assert metrics["unreadableAbstentionRate"] == 1.0


def test_cap_color_accuracy_uses_known_labels_and_reported_colors_only() -> None:
    rows = [
        _row(1, 1, label_color="white", observed_color="White", index=1),
        _row(2, 2, label_color="blue", observed_color="white", index=2),
        _row(3, 3, label_color="unknown", observed_color="white", index=3),
        _row(4, 4, label_color=None, observed_color="white", index=4),
        _row(5, 5, label_color="red", observed_color=None, index=5),
    ]

    metrics = compute_metrics(rows)

    assert metrics["capColorEvaluated"] == 2
    assert metrics["capColorAccuracy"] == 0.5


def test_cap_color_accuracy_is_undefined_without_comparable_rows() -> None:
    assert compute_metrics([_row(1, 1)])["capColorAccuracy"] is None


def test_calibration_bins_are_fixed_and_cover_only_non_null_predictions() -> None:
    rows = [
        _row(6, 6, 0.00, index=1),
        _row(6, 8, 0.49, index=2),
        _row(6, 6, 0.50, index=3),  # lower edge of the second bin
        _row(6, 6, 0.70, index=4),
        _row(6, 8, 0.79, index=5),
        _row(6, 6, 0.80, index=6),
        _row(6, 8, 0.89, index=7),
        _row(6, 6, 0.90, index=8),
        _row(6, 6, 1.00, index=9),  # the last bin includes 1.0
        _row(UNREADABLE, 4, 0.95, index=10),
        _row(6, None, 0.60, index=11),  # abstention: excluded
    ]

    table = calibration_table(rows)

    assert [b["bin"] for b in table] == [
        "[0.0, 0.5)",
        "[0.5, 0.7)",
        "[0.7, 0.8)",
        "[0.8, 0.9)",
        "[0.9, 1.0]",
    ]
    assert [b["count"] for b in table] == [2, 1, 2, 2, 3]
    assert [b["correct"] for b in table] == [1, 1, 1, 1, 2]
    assert [b["wrong"] for b in table] == [1, 0, 1, 1, 1]
    assert table[4]["accuracy"] == pytest.approx(2 / 3, abs=1e-4)
    assert table[4]["meanConfidence"] == pytest.approx((0.9 + 1.0 + 0.95) / 3, abs=1e-4)


def test_empty_calibration_bins_report_no_accuracy() -> None:
    table = calibration_table([])

    assert [b["count"] for b in table] == [0] * 5
    assert [b["accuracy"] for b in table] == [None] * 5
    assert [b["meanConfidence"] for b in table] == [None] * 5


def test_compute_metrics_of_nothing_is_all_zero_and_undefined() -> None:
    metrics = compute_metrics([])

    assert metrics["scoredSheets"] == 0
    assert metrics["readableAccuracy"] is None
    assert metrics["confidentWrongRate"] is None


def test_row_to_dict_uses_the_report_field_names() -> None:
    row = _row(6, 8, 0.85, label_color="white", observed_color="blue")

    payload = row.to_dict()

    assert set(payload) == {
        "sheet",
        "eventIndex",
        "visibleCap",
        "labelCapColor",
        "predictedCap",
        "confidence",
        "observedCapColor",
        "outcome",
        "skippedByFilter",
        "costUsd",
        "error",
    }
    assert payload["outcome"] == OUTCOME_WRONG
