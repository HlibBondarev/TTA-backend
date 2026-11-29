"""Full-match ground-truth evaluation tests on a synthetic fixture (no real labels, no API calls).

Expected values below are derived by hand from
``tests/fixtures/eval/synthetic_full_match_{ground_truth,draft}.json``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from video_analyzer.cli import main as cli_main
from video_analyzer.eval.full_match import (
    FullMatchReport,
    MatchMode,
    available_match_modes,
    evaluate_full_match,
    format_full_match_report,
    period_at,
)
from video_analyzer.eval.schema import (
    EvalDraft,
    FullMatchGroundTruth,
    GroundTruthLabels,
    parse_labels,
)
from video_analyzer.eval.scoring import DEFAULT_TOLERANCE_SEC

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "eval"
TRUTH_FIXTURE = FIXTURES / "synthetic_full_match_ground_truth.json"
DRAFT_FIXTURE = FIXTURES / "synthetic_full_match_draft.json"
CLIP_LABELS_FIXTURE = FIXTURES / "synthetic_labels.json"


def _truth_payload() -> dict[str, Any]:
    return json.loads(TRUTH_FIXTURE.read_text(encoding="utf-8"))


def _draft_payload() -> dict[str, Any]:
    return json.loads(DRAFT_FIXTURE.read_text(encoding="utf-8"))


def _load() -> tuple[EvalDraft, FullMatchGroundTruth]:
    draft = EvalDraft.model_validate(_draft_payload())
    truth = parse_labels(TRUTH_FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(truth, FullMatchGroundTruth)
    return draft, truth


def _report(mode: MatchMode) -> FullMatchReport:
    draft, truth = _load()
    return evaluate_full_match(draft, truth, match_mode=mode)


def _pair(ratio) -> tuple[int, int]:
    return ratio.numerator, ratio.denominator


# --------------------------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------------------------


def test_parse_labels_dispatches_on_schema_version() -> None:
    _, truth = _load()
    assert len(truth.periods) == 2
    assert len(truth.ground_truth_events) == 8
    assert len(truth.ground_truth_time_anchors) == 8
    assert len(truth.v3_model_comparisons) == 7
    assert truth.ground_truth_events[5].accepted_cap_numbers == frozenset({5, 9})

    clip = parse_labels(CLIP_LABELS_FIXTURE.read_text(encoding="utf-8"))
    assert isinstance(clip, GroundTruthLabels)
    assert clip.clip_id == "synthetic-fixture"


def test_default_tolerance_is_five_seconds() -> None:
    assert DEFAULT_TOLERANCE_SEC == 5.0
    assert _report(MatchMode.MAPPED).tolerance_sec == 5.0


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda p: p.update(unexpectedTopLevel=1), id="top-level"),
        pytest.param(lambda p: p["groundTruthEvents"][0].update(timeSec=1.0), id="event"),
        pytest.param(lambda p: p["groundTruthTimeAnchors"][0].update(time=1.0), id="anchor"),
        pytest.param(lambda p: p["periods"][0].update(start=1.0), id="period"),
        pytest.param(lambda p: p["v3ModelComparisons"][0].update(draftId="x"), id="comparison"),
        pytest.param(
            lambda p: p["v3ModelComparisons"][0]["groundTruth"].update(cap=1), id="comparison-gt"
        ),
    ],
)
def test_unknown_keys_fail_validation_loudly(mutate) -> None:
    payload = _truth_payload()
    mutate(payload)
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        parse_labels(json.dumps(payload))


def test_renamed_clip_label_key_fails_instead_of_parsing_zero_labels() -> None:
    payload = json.loads(CLIP_LABELS_FIXTURE.read_text(encoding="utf-8"))
    payload["events"][0]["videoTimeSec"] = payload["events"][0].pop("timeSec")
    with pytest.raises(ValidationError):
        parse_labels(json.dumps(payload))


def test_full_match_file_without_its_schema_version_is_rejected() -> None:
    payload = _truth_payload()
    del payload["schemaVersion"]
    with pytest.raises(ValidationError, match="clipId"):
        parse_labels(json.dumps(payload))


def test_comparison_rows_must_link_to_exactly_one_ground_truth_event() -> None:
    payload = _truth_payload()
    payload["v3ModelComparisons"][0]["debugId"] = "e99"
    payload["v3ModelComparisons"][0]["groundTruth"]["videoTimeSec"] = 999.0
    with pytest.raises(ValidationError, match="row 1 must link to exactly one"):
        parse_labels(json.dumps(payload))


def test_comparison_falls_back_to_time_and_definition_when_source_differs() -> None:
    payload = _truth_payload()
    payload["groundTruthEvents"][0]["source"] = "renamed_source"
    truth = parse_labels(json.dumps(payload))
    assert isinstance(truth, FullMatchGroundTruth)
    assert truth.linked_event_index(truth.v3_model_comparisons[0]) == 0


def test_anchor_evidence_is_never_validated_or_compared() -> None:
    truth_payload = _truth_payload()
    for anchor in truth_payload["groundTruthTimeAnchors"]:
        anchor["evidence"] = {"any": ["shape", 1]}
        anchor["coachNote"] = 42
    draft_payload = _draft_payload()
    for anchor in draft_payload["timeAnchors"]:
        anchor["evidence"] = "completely different text"
    truth = parse_labels(json.dumps(truth_payload))
    assert isinstance(truth, FullMatchGroundTruth)

    mutated = evaluate_full_match(EvalDraft.model_validate(draft_payload), truth)

    assert mutated.anchors == _report(MatchMode.MAPPED).anchors


# --------------------------------------------------------------------------------------------
# Event metrics
# --------------------------------------------------------------------------------------------


def test_mapped_mode_event_type_precision_and_recall() -> None:
    events = _report(MatchMode.MAPPED).events
    assert (events.predicted_events, events.labeled_events, events.matched_events) == (8, 8, 6)
    assert _pair(events.exact_row_level) == (5, 8)
    # Row 2 has the right type but is 8 s late, so it fails the strict check.
    assert _pair(events.exact_strict) == (4, 8)
    assert _pair(events.exact_recall) == (5, 8)
    assert _pair(events.real_event_precision) == (6, 8)
    assert _pair(events.any_label_recall) == (6, 8)
    assert events.exact_row_level.value == pytest.approx(0.625)


def test_time_mode_event_type_precision_and_recall() -> None:
    events = _report(MatchMode.TIME).events
    # Row 2 (8 s late) is unmatched by time; the unmapped goal at 499 s matches by time.
    assert events.matched_events == 6
    assert _pair(events.exact_row_level) == (5, 8)
    assert _pair(events.exact_strict) == (5, 8)
    assert _pair(events.real_event_precision) == (6, 8)


def test_exact_type_by_ground_truth_period() -> None:
    mapped = _report(MatchMode.MAPPED).events.exact_by_period
    assert {key: _pair(ratio) for key, ratio in mapped.items()} == {"1": (2, 4), "2": (3, 4)}
    timed = _report(MatchMode.TIME).events.exact_by_period
    assert {key: _pair(ratio) for key, ratio in timed.items()} == {"1": (1, 4), "2": (4, 4)}


def test_period_label_accuracy_uses_ground_truth_period_of_each_row() -> None:
    # Rows 3 and 7 carry the wrong period number; the false-positive row uses the mapping period.
    assert _pair(_report(MatchMode.MAPPED).events.period_label) == (6, 8)


def test_period_at_uses_whistle_boundaries() -> None:
    _, truth = _load()
    assert period_at(truth.periods, 0.0) == 1
    assert period_at(truth.periods, 310.0) == 1
    assert period_at(truth.periods, 320.0) == 2
    assert period_at([], 10.0) is None


def test_auto_confirm_precision_counts_unmatched_auto_confirms_as_wrong() -> None:
    # Auto-confirmed rows 1, 3, 4, 5 and 8: row 3 has the wrong type, row 4 is a false
    # positive and row 8 is absent from the mapping.
    assert _pair(_report(MatchMode.MAPPED).auto_confirm_precision) == (2, 5)
    # By time, row 8 matches the goal at 500 s with the right cap.
    assert _pair(_report(MatchMode.TIME).auto_confirm_precision) == (3, 5)


def test_cap_accuracy_accepts_any_cap_number_candidate() -> None:
    # Capped pairs: #12 ok, #4 ok, #7 unresolved, {5, 9} resolved 9 ok, #2 resolved 5 wrong.
    assert _pair(_report(MatchMode.MAPPED).cap_accuracy) == (3, 5)


def test_lead_to_goal_precision_recall_and_goal_violations() -> None:
    mapped = _report(MatchMode.MAPPED).lead_to_goal
    assert _pair(mapped.precision) == (1, 3)
    assert _pair(mapped.recall) == (1, 2)
    assert mapped.set_on_goal_definitions == 2

    timed = _report(MatchMode.TIME).lead_to_goal
    assert _pair(timed.precision) == (0, 3)
    assert _pair(timed.recall) == (0, 2)


# --------------------------------------------------------------------------------------------
# Anchor metrics
# --------------------------------------------------------------------------------------------


def test_mapped_anchor_pairing_offsets_and_period_metric() -> None:
    anchors = _report(MatchMode.MAPPED).anchors
    assert (anchors.matched_anchors, anchors.missed_anchors, anchors.false_anchors) == (7, 1, 1)
    assert _pair(anchors.within_precise) == (4, 8)
    # The StoppageStart labeled P2 is paired even though the draft says P1.
    assert _pair(anchors.period_label) == (6, 7)

    period_start = anchors.offsets_by_type["PeriodStart"]
    # Scored against the first ball touch: 9.0 - 15.0 and 325.8 - 326.0.
    assert period_start.count == 2
    assert period_start.mean_offset_sec == pytest.approx(-3.1)
    assert period_start.max_offset_sec == pytest.approx(-6.0)
    assert anchors.offsets_by_type["StoppageEnd"].max_offset_sec == pytest.approx(20.0)
    assert anchors.offsets_by_type["StoppageEnd"].mean_offset_sec == pytest.approx(11.5)

    whistle = anchors.period_start_whistle_offset
    assert (whistle.count, whistle.mean_offset_sec, whistle.max_offset_sec) == (2, 2.9, 5.8)


def test_time_anchor_pairing_scores_period_start_against_first_touch() -> None:
    anchors = _report(MatchMode.TIME).anchors
    # The P1 whistle-placed PeriodStart is 6 s before first touch, outside the 5 s tolerance.
    assert (anchors.matched_anchors, anchors.missed_anchors, anchors.false_anchors) == (5, 3, 3)
    assert anchors.offsets_by_type["PeriodStart"].count == 1
    assert _pair(anchors.within_precise) == (4, 8)
    assert _pair(anchors.period_label) == (4, 5)


# --------------------------------------------------------------------------------------------
# Modes, validation, CLI
# --------------------------------------------------------------------------------------------


def test_available_modes_fall_back_to_time_when_mapping_does_not_resolve() -> None:
    draft, truth = _load()
    assert available_match_modes(draft, truth) == [MatchMode.MAPPED, MatchMode.TIME]

    foreign = copy.deepcopy(_draft_payload())
    for event in foreign["events"]:
        event["id"] = None
    foreign_draft = EvalDraft.model_validate(foreign)
    assert available_match_modes(foreign_draft, truth) == [MatchMode.TIME]
    with pytest.raises(ValueError, match="mapped mode needs"):
        evaluate_full_match(foreign_draft, truth, match_mode=MatchMode.MAPPED)


def test_invalid_tolerance_is_rejected() -> None:
    draft, truth = _load()
    for invalid in (-1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="finite, non-negative"):
            evaluate_full_match(draft, truth, tolerance_sec=invalid)


def test_report_text_and_dict_are_complete() -> None:
    report = _report(MatchMode.MAPPED)
    text = format_full_match_report(report, "synthetic")
    for fragment in (
        "[mapped]",
        "Exact type (row level):     62.5% (5/8)",
        "Exact type by GT period:    Q1 2/4, Q2 3/4",
        "Auto-confirm precision:     40.0% (2/5)",
        "isLeadToGoal on goals:      2",
        "Anchors within 0.5s:        50.0% (4/8)",
        "PeriodStart vs whistle:",
    ):
        assert fragment in text
    payload = report.to_dict()
    json.dumps(payload)
    assert payload["events"]["exact_strict"] == {"numerator": 4, "denominator": 8, "value": 0.5}


def test_evaluate_cli_reports_both_modes_and_writes_json(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    json_out = tmp_path / "reports" / "full.json"
    exit_code = cli_main(
        [
            "evaluate",
            "--draft",
            str(DRAFT_FIXTURE),
            "--labels",
            str(TRUTH_FIXTURE),
            "--json-out",
            str(json_out),
        ]
    )
    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "[mapped] (tolerance +/-5s)" in stdout
    assert "[time] (tolerance +/-5s)" in stdout
    payload = json.loads(json_out.read_text(encoding="utf-8"))
    assert set(payload["reports"]) == {"mapped", "time"}
    assert payload["reports"]["mapped"]["events"]["exact_row_level"]["numerator"] == 5


def test_evaluate_cli_single_match_mode(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["evaluate", "--draft", str(DRAFT_FIXTURE), "--labels", str(TRUTH_FIXTURE)]
    assert cli_main([*args, "--match-mode", "time"]) == 0
    stdout = capsys.readouterr().out
    assert "[time]" in stdout
    assert "[mapped]" not in stdout


def test_evaluate_cli_rejects_mapped_mode_for_clip_labels(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    args = ["evaluate", "--draft", str(DRAFT_FIXTURE), "--labels", str(CLIP_LABELS_FIXTURE)]
    assert cli_main([*args, "--match-mode", "mapped"]) == 2
    assert "needs full-match ground truth" in capsys.readouterr().err

    json_out = tmp_path / "clip.json"
    assert cli_main([*args, "--json-out", str(json_out)]) == 0
    assert json.loads(json_out.read_text(encoding="utf-8"))["clipId"] == "synthetic-fixture"


def test_evaluate_cli_reports_invalid_ground_truth(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    payload = _truth_payload()
    payload["groundTruthEvents"][0]["renamedKey"] = True
    bad = tmp_path / "bad_truth.json"
    bad.write_text(json.dumps(payload), encoding="utf-8")
    assert cli_main(["evaluate", "--draft", str(DRAFT_FIXTURE), "--labels", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "invalid draft or labels" in err
    assert "renamedKey" in err

    not_json = tmp_path / "not_json.json"
    not_json.write_text("{not json", encoding="utf-8")
    assert cli_main(["evaluate", "--draft", str(DRAFT_FIXTURE), "--labels", str(not_json)]) == 2
