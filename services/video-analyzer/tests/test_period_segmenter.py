"""Tests for chronological period segmentation after verification (issue #175)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support import CODE_STEAL
from video_analyzer.cli import main as cli_main
from video_analyzer.eval.full_match import MatchMode, evaluate_full_match
from video_analyzer.eval.period_replay import (
    oracle_boundary_anchors,
    replay_period_segmentation,
    rules_for_replay,
)
from video_analyzer.eval.schema import EvalDraft, FullMatchGroundTruth, parse_labels
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import (
    OUTSIDE_PERIOD_REASON,
    PERIOD_BOUNDARY_INFERRED,
    PERIOD_ZERO_ACTIVE_TIME_REASON,
    PeriodRules,
    PeriodSegmenter,
    clean_active_seconds,
    group_period_boundaries,
    number_periods,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport.profile import WaterPoloProfile

START = TimeAnchorType.PERIOD_START
END = TimeAnchorType.PERIOD_END
STOP = TimeAnchorType.STOPPAGE_START
RESUME = TimeAnchorType.STOPPAGE_END

WATER_POLO_RULES = rules_for_replay(WaterPoloProfile(), periods_count=4, period_minutes=8.0)
FULL_MATCH_SEC = 2410.0

# Ground-truth period boundaries of the v3 full match (first ball touch .. period end).
GT_BOUNDARIES: tuple[tuple[float, float], ...] = (
    (16.0, 543.0),
    (567.5, 1156.5),
    (1171.0, 1784.5),
    (1807.0, 2404.5),
)
# Ground-truth stoppages of the v3 full match, per period.
GT_STOPPAGES: tuple[tuple[tuple[float, float], ...], ...] = (
    ((230.0, 279.0),),
    ((694.5, 722.5), (745.5, 761.0), (802.5, 819.0), (1065.0, 1103.0)),
    ((1338.0, 1363.0), (1384.0, 1400.0), (1446.0, 1469.0), (1709.0, 1735.0)),
    (
        (1873.0, 1890.0),
        (1932.0, 1953.0),
        (1989.0, 2004.0),
        (2109.0, 2130.0),
        (2208.0, 2225.0),
        (2267.0, 2299.0),
    ),
)

V3_DRAFT = Path(__file__).resolve().parents[1] / "output" / "full_match_v3_draft.json"
FULL_MATCH_LABELS = (
    Path(__file__).resolve().parents[1] / "eval_labels" / "full_match_ground_truth.json"
)


def _anchor(
    time_sec: float, anchor_type: TimeAnchorType, label: int = 1, *, verified: bool = True
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=label,
        type=anchor_type,
        confidence=0.95,
        verified=verified,
    )


def _event(context: AnalysisContext, time_sec: float, label: int = 1) -> Pass1EventCandidate:
    definition = next(d for d in context.event_catalog if d.prompt_code == CODE_STEAL)
    return Pass1EventCandidate(
        video_time_sec=time_sec,
        definition=definition,
        period_number=label,
        actor_bbox_normalized=None,
        pool_zone_hint=None,
        cap_color_hint=None,
        confidence=0.9,
    )


def _boundaries(
    pairs: tuple[tuple[float, float], ...], label: int = 1
) -> list[Pass1AnchorCandidate]:
    return [
        _anchor(t, kind, label) for start, end in pairs for t, kind in ((start, START), (end, END))
    ]


def _segment(
    anchors: list[Pass1AnchorCandidate],
    events: list[Pass1EventCandidate] | None = None,
    rules: PeriodRules = WATER_POLO_RULES,
    duration: float = FULL_MATCH_SEC,
):
    return PeriodSegmenter(rules).segment(anchors, events or [], duration)


def _by_period(anchors: list[Pass1AnchorCandidate], number: int) -> list[Pass1AnchorCandidate]:
    return [a for a in anchors if a.period_number == number]


# ----------------------------------------------------------------------------- numbering


def test_numbering_ignores_labels_when_every_period_was_observed() -> None:
    assert number_periods([3, 1, 1, 2], periods_count=4) == [1, 2, 3, 4]


def test_numbering_places_a_partial_recording_by_its_label_hint() -> None:
    assert number_periods([3], periods_count=4) == [3]
    assert number_periods([1, 4], periods_count=4) == [1, 4]
    assert number_periods([None, None], periods_count=4) == [1, 2]


def test_numbering_never_pushes_regular_periods_past_the_period_count() -> None:
    assert number_periods([5, 5], periods_count=4) == [3, 4]


# ----------------------------------------------------------------------------- segmentation


def test_out_of_order_raw_labels_are_renumbered_by_time(sample_context: AnalysisContext) -> None:
    anchors = [
        *_boundaries((GT_BOUNDARIES[0],), label=3),
        *_boundaries((GT_BOUNDARIES[1],), label=1),
        *_boundaries((GT_BOUNDARIES[2],), label=1),
        *_boundaries((GT_BOUNDARIES[3],), label=2),
        _anchor(1873.0, STOP, label=1),
        _anchor(1890.0, RESUME, label=1),
    ]
    events = [
        _event(sample_context, 100.0, label=2),
        _event(sample_context, 700.0, label=1),
        _event(sample_context, 1500.0, label=1),
        _event(sample_context, 2000.0, label=1),
    ]

    result = _segment(anchors, events)

    assert [event.period_number for event in events] == [1, 2, 3, 4]
    assert [p.period_number for p in result.periods] == [1, 2, 3, 4]
    assert [a.period_number for a in result.anchors if a.type == STOP] == [4]
    assert result.inferred_boundary_count == 0
    assert result.observed_boundary_count == 8


def test_missing_period_end_is_inferred_before_the_next_period_start(
    sample_context: AnalysisContext,
) -> None:
    anchors = [
        _anchor(16.0, START),
        _anchor(567.5, START),
        _anchor(1156.5, END),
    ]
    late_p1 = _event(sample_context, 530.0)
    sprint_p2 = _event(sample_context, 560.0)

    result = _segment(anchors, [late_p1, sprint_p2])

    first = result.periods[0]
    assert first.end_inferred is True
    assert first.start_inferred is False
    assert 530.0 <= first.end.video_time_sec < 567.5
    assert first.end.needs_review is True
    assert first.end.evidence is not None
    assert first.end.evidence.startswith(PERIOD_BOUNDARY_INFERRED)
    assert late_p1.period_number == 1
    # Within the swim-off lead before the next PeriodStart: owned by period 2, not flagged.
    assert sprint_p2.period_number == 2
    assert sprint_p2.needs_review is False
    assert result.inferred_boundary_count == 1


def test_missing_period_start_is_inferred_after_the_previous_period_end(
    sample_context: AnalysisContext,
) -> None:
    anchors = [
        _anchor(16.0, START),
        _anchor(543.0, END),
        _anchor(1156.5, END),
    ]
    first_p2 = _event(sample_context, 570.0)

    result = _segment(anchors, [first_p2])

    second = result.periods[1]
    assert second.start_inferred is True
    assert 543.0 < second.start.video_time_sec <= 570.0
    assert second.start.type == START
    assert second.start.period_number == 2
    assert first_p2.period_number == 2
    assert all(p.active_sec > 0.0 for p in result.periods)


def test_inferred_start_is_bounded_by_the_break_without_evidence() -> None:
    anchors = [_anchor(16.0, START), _anchor(543.0, END), _anchor(1156.5, END)]

    result = _segment(anchors)

    # No evidence inside period 2: the start sits one nominal break after period 1 ended.
    assert result.periods[1].start.video_time_sec == 543.0 + WATER_POLO_RULES.break_after(1)


def test_stoppages_near_boundaries_are_kept_inside_and_discarded_outside() -> None:
    anchors = [
        *_boundaries(GT_BOUNDARIES[:2]),
        _anchor(20.0, STOP),
        _anchor(30.0, RESUME),
        _anchor(540.0, STOP),
        _anchor(548.0, RESUME),
        _anchor(550.0, STOP),
        _anchor(555.0, RESUME),
    ]

    result = _segment(anchors)

    first = _by_period(result.anchors, 1)
    assert [(a.type, a.video_time_sec) for a in first] == [
        (START, 16.0),
        (STOP, 20.0),
        (RESUME, 30.0),
        (STOP, 540.0),
        (END, 543.0),
    ]
    discarded = sorted(item.anchor.video_time_sec for item in result.discarded)
    assert discarded == [548.0, 550.0, 555.0]
    assert all(item.reason == "outside every period" for item in result.discarded)
    assert [(a.type, a.video_time_sec) for a in _by_period(result.anchors, 2)] == [
        (START, 567.5),
        (END, 1156.5),
    ]


def test_event_inside_a_break_is_kept_on_the_nearest_period_and_flagged(
    sample_context: AnalysisContext,
) -> None:
    anchors = _boundaries(GT_BOUNDARIES[:2])
    in_break = _event(sample_context, 546.0)
    sprint = _event(sample_context, 560.0)

    result = _segment(anchors, [in_break, sprint])

    assert in_break.period_number == 1
    assert in_break.needs_review is True
    assert OUTSIDE_PERIOD_REASON in in_break.review_reasons
    assert sprint.period_number == 2
    assert sprint.needs_review is False
    assert any("outside every period" in w for w in result.warnings)


def test_period_whose_stoppage_swallows_all_play_keeps_positive_active_time(
    sample_context: AnalysisContext,
) -> None:
    anchors = [_anchor(100.0, START), _anchor(100.0, STOP), _anchor(400.0, END)]
    event = _event(sample_context, 200.0)

    result = _segment(anchors, [event], duration=500.0)

    assert result.periods[0].active_sec == pytest.approx(300.0)
    assert [a.type for a in result.anchors] == [START, END]
    assert PERIOD_ZERO_ACTIVE_TIME_REASON in event.review_reasons
    assert any("no active play time" in w for w in result.warnings)


def test_clip_without_period_boundaries_gets_inferred_boundaries_and_active_time(
    sample_context: AnalysisContext,
) -> None:
    # The clip1 shape: only a stoppage pair, which gives zero active time to the SQL normalizer.
    anchors = [_anchor(208.0, STOP), _anchor(232.0, RESUME)]
    events = [_event(sample_context, 3.0), _event(sample_context, 238.0)]

    result = _segment(anchors, events, duration=240.24)

    assert clean_active_seconds(anchors) == 0.0
    assert len(result.periods) == 1
    period = result.periods[0]
    assert period.start_inferred is True
    assert period.end_inferred is True
    assert period.active_sec > 0.0
    assert {a.period_number for a in result.anchors} == {1}
    assert [event.period_number for event in events] == [1, 1]


def test_raw_label_hint_keeps_a_clip_from_a_later_period_numbered_as_such(
    sample_context: AnalysisContext,
) -> None:
    anchors = [_anchor(30.0, START, label=3)]
    event = _event(sample_context, 60.0, label=3)

    result = _segment(anchors, [event], duration=120.0)

    assert result.periods[0].period_number == 3
    assert event.period_number == 3
    assert result.periods[0].end.video_time_sec == 60.0


def test_more_periods_than_configured_are_flagged_for_review() -> None:
    pairs = (*GT_BOUNDARIES, (2420.0, 2700.0))

    result = _segment(_boundaries(pairs), duration=2800.0)

    assert [p.period_number for p in result.periods] == [1, 2, 3, 4, 5]
    assert result.periods[-1].start.needs_review is True
    assert any("periods although the match has 4" in w for w in result.warnings)


def test_duplicate_boundaries_collapse_to_the_earliest_start_and_latest_end() -> None:
    anchors = [
        _anchor(16.0, START),
        _anchor(18.0, START, label=2),
        _anchor(540.0, END),
        _anchor(543.0, END, label=3),
    ]

    result = _segment(anchors)

    assert [(a.type, a.video_time_sec) for a in result.anchors] == [(START, 16.0), (END, 543.0)]
    assert sorted(item.anchor.video_time_sec for item in result.discarded) == [18.0, 540.0]
    assert all(item.reason == "duplicate period boundary" for item in result.discarded)


def test_degenerate_period_without_measurable_play_is_left_unanchored(
    sample_context: AnalysisContext,
) -> None:
    # A PeriodEnd at the very first frame leaves no room for any start before it.
    event = _event(sample_context, 0.0)

    result = _segment([_anchor(0.0, END)], [event], duration=10.0)

    period = result.periods[0]
    assert period.anchored is False
    assert result.anchors == []
    assert PERIOD_ZERO_ACTIVE_TIME_REASON in event.review_reasons


def test_break_after_falls_back_to_the_default_beyond_the_period_count() -> None:
    assert WATER_POLO_RULES.break_after(2) == 180.0
    assert WATER_POLO_RULES.break_after(1) == 120.0
    assert WATER_POLO_RULES.break_after(9) == WATER_POLO_RULES.default_break_sec


def test_no_anchors_and_no_events_is_a_no_op() -> None:
    result = _segment([], [])

    assert result.periods == []
    assert result.anchors == []


# ----------------------------------------------------------------------------- v3 replays


def test_oracle_boundaries_assign_every_boundary_adjacent_row_to_its_period(
    sample_context: AnalysisContext,
) -> None:
    # Draft rows of v3 that sit next to a boundary, with their ground-truth period.
    rows = {18.5: 1, 38.5: 1, 568.0: 2, 583.0: 2, 1142.0: 2, 1193.0: 3, 1777.0: 3}
    rows |= {1806.0: 4, 1824.5: 4}
    events = [_event(sample_context, time_sec) for time_sec in rows]

    _segment(_boundaries(GT_BOUNDARIES), events)

    assert [event.period_number for event in events] == list(rows.values())
    assert not any(event.needs_review for event in events)


def test_sql_clean_time_replica_has_active_time_and_k_near_one_on_ground_truth() -> None:
    anchors = _boundaries(GT_BOUNDARIES)
    for pairs in GT_STOPPAGES:
        for stop, resume in pairs:
            anchors += [_anchor(stop, STOP), _anchor(resume, RESUME)]

    result = _segment(anchors)

    assert len(result.periods) == 4
    for period in result.periods:
        active = clean_active_seconds(_by_period(result.anchors, period.period_number))
        assert active == pytest.approx(period.active_sec)
        assert active > 0.0
        factor = WATER_POLO_RULES.nominal_period_sec / active
        assert 0.8 <= factor <= 1.2, (period.period_number, factor)


def test_v3_surviving_anchors_never_produce_a_period_without_active_time(
    sample_context: AnalysisContext,
) -> None:
    stoppage_pairs = (
        (230.0, 255.0),
        (694.5, 710.0),
        (745.5, 761.0),
        (802.5, 819.0),
        (1012.0, 1017.0),
        (1065.0, 1085.0),
        (1119.0, 1125.0),
        (1338.0, 1363.0),
        (1415.0, 1427.0),
        (1446.0, 1454.0),
        (1709.0, 1735.0),
    )
    anchors = [_anchor(9.0, START), _anchor(1784.5, END), _anchor(2404.5, END, label=4)]
    for stop, resume in stoppage_pairs:
        anchors += [_anchor(stop, STOP), _anchor(resume, RESUME)]
    events = [_event(sample_context, 1806.0), _event(sample_context, 2300.0)]

    result = _segment(anchors, events)

    assert result.observed_boundary_count == 3
    assert result.inferred_boundary_count == 1
    assert [p.period_number for p in result.periods] == [1, 4]
    assert all(p.active_sec > 0.0 for p in result.periods)
    assert [event.period_number for event in events] == [4, 4]


@pytest.mark.skipif(
    not (V3_DRAFT.is_file() and FULL_MATCH_LABELS.is_file()),
    reason="local full-match draft and ground truth are not committed",
)
def test_oracle_replay_on_the_local_v3_draft_labels_all_rows_correctly() -> None:
    draft = json.loads(V3_DRAFT.read_text(encoding="utf-8"))
    truth = parse_labels(FULL_MATCH_LABELS.read_text(encoding="utf-8"))
    assert isinstance(truth, FullMatchGroundTruth)

    replay = replay_period_segmentation(draft, WATER_POLO_RULES, oracle_boundary_anchors(truth))
    report = evaluate_full_match(
        EvalDraft.model_validate(replay.draft), truth, 5.0, MatchMode.MAPPED
    )

    assert report.events.period_label.numerator == 65
    assert report.events.period_label.denominator == 65
    assert replay.zero_active_periods == []


# ----------------------------------------------------------------------------- CLI

EVAL_FIXTURES = Path(__file__).resolve().parent / "fixtures" / "eval"
SYNTHETIC_TRUTH = EVAL_FIXTURES / "synthetic_full_match_ground_truth.json"
SYNTHETIC_DRAFT = EVAL_FIXTURES / "synthetic_full_match_draft.json"


def test_replay_periods_cli_oracle_writes_a_resegmented_draft(tmp_path: Path) -> None:
    draft_out = tmp_path / "replayed.json"
    summary_out = tmp_path / "summary.json"

    status = cli_main(
        [
            "replay-periods",
            "--draft",
            str(SYNTHETIC_DRAFT),
            "--labels",
            str(SYNTHETIC_TRUTH),
            "--oracle",
            "--draft-out",
            str(draft_out),
            "--json-out",
            str(summary_out),
        ]
    )

    assert status == 0
    replayed = json.loads(draft_out.read_text(encoding="utf-8"))
    assert [event["periodNumber"] for event in replayed["events"]] == [1, 1, 1, 1, 2, 2, 2, 2]
    assert {anchor["type"] for anchor in replayed["timeAnchors"]} == {"PeriodStart", "PeriodEnd"}
    summary = json.loads(summary_out.read_text(encoding="utf-8"))
    assert summary["observedBoundaries"] == 4
    assert summary["inferredBoundaries"] == 0
    assert summary["zeroActivePeriods"] == []


def test_replay_periods_cli_on_draft_anchors_reports_every_period(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    draft_out = tmp_path / "replayed.json"

    status = cli_main(
        ["replay-periods", "--draft", str(SYNTHETIC_DRAFT), "--draft-out", str(draft_out)]
    )

    assert status == 0
    output = capsys.readouterr().out
    assert "Period segmentation replay (draft anchors)" in output
    assert "Periods with zero active time: none" in output
    replayed = json.loads(draft_out.read_text(encoding="utf-8"))
    assert {event["periodNumber"] for event in replayed["events"]} == {1, 2}


def test_replay_periods_cli_rejects_oracle_without_labels(tmp_path: Path) -> None:
    args = ["replay-periods", "--draft", str(SYNTHETIC_DRAFT), "--oracle"]

    assert cli_main([*args, "--draft-out", str(tmp_path / "out.json")]) == 2


def test_replay_periods_cli_never_overwrites_the_input_draft(tmp_path: Path) -> None:
    draft = tmp_path / "draft.json"
    draft.write_text(SYNTHETIC_DRAFT.read_text(encoding="utf-8"), encoding="utf-8")
    original = draft.read_text(encoding="utf-8")

    status = cli_main(["replay-periods", "--draft", str(draft), "--draft-out", str(draft)])

    assert status == 2
    assert draft.read_text(encoding="utf-8") == original


# ----------------------------------------------------------------------------- review fixes


def test_a_chain_of_nearby_end_detections_cannot_absorb_a_separate_period_end() -> None:
    anchors = [_anchor(10.0, START), *(_anchor(t, END) for t in (500.0, 665.0, 830.0, 1000.0))]

    slots = group_period_boundaries(anchors, WATER_POLO_RULES.duplicate_window_sec)

    assert len(slots) == 2
    assert [m.video_time_sec for m in slots[0].members] == [10.0, 500.0, 665.0]
    assert [m.video_time_sec for m in slots[1].members] == [830.0, 1000.0]


def test_stoppage_spanning_the_whole_period_is_dropped_with_a_deterministic_tie_order() -> None:
    # The inferred PeriodStart shares 10 s with the StoppageStart: openers sort first, so the
    # replica sees zero active time (as the exported list does) and drops the stoppage.
    anchors = [_anchor(10.0, STOP), _anchor(100.0, RESUME), _anchor(100.0, END)]

    result = _segment(anchors, duration=200.0)

    assert result.periods[0].start.video_time_sec == 10.0
    assert result.periods[0].active_sec == pytest.approx(90.0)
    assert [a.type for a in result.anchors] == [START, END]


def test_stoppage_leaving_live_play_is_kept_with_the_same_tie_order() -> None:
    anchors = [_anchor(10.0, STOP), _anchor(90.0, RESUME), _anchor(100.0, END)]

    result = _segment(anchors, duration=200.0)

    assert result.periods[0].active_sec == pytest.approx(10.0)
    assert [a.type for a in result.anchors] == [START, STOP, RESUME, END]


def test_inferred_period_end_never_exceeds_the_footage() -> None:
    fits = _segment([_anchor(99.0, START)], duration=100.0)
    too_late = _segment([_anchor(100.0, START)], duration=100.0)

    assert fits.periods[0].end.video_time_sec == 100.0
    assert fits.periods[0].active_sec == pytest.approx(1.0)
    assert too_late.periods[0].anchored is False
    assert too_late.anchors == []


def test_endpoints_removed_by_final_pruning_are_recorded_as_discarded() -> None:
    anchors = [
        *_boundaries(((10.0, 100.0), (110.0, 400.0))),
        _anchor(95.0, STOP),
        _anchor(125.0, RESUME),
    ]

    result = _segment(anchors, duration=500.0)

    discarded = {item.anchor.video_time_sec: item.reason for item in result.discarded}
    assert discarded == {125.0: "orphan StoppageEnd without a preceding start"}
    assert [a.video_time_sec for a in _by_period(result.anchors, 1)] == [10.0, 95.0, 100.0]


def test_replay_reports_boundaries_inferred_by_an_earlier_run_as_inferred(tmp_path: Path) -> None:
    draft = {
        "videoMetadata": {"durationSec": 600.0},
        "timeAnchors": [
            {"type": "PeriodStart", "videoTimeSec": 10.0, "periodNumber": 1},
            {
                "type": "PeriodEnd",
                "videoTimeSec": 500.0,
                "periodNumber": 1,
                "evidence": f"{PERIOD_BOUNDARY_INFERRED}: inferred from the end of footage.",
            },
        ],
        "events": [],
    }

    replay = replay_period_segmentation(draft, WATER_POLO_RULES)

    assert replay.observed_boundaries == 1
    assert replay.inferred_boundaries == 1
    assert replay.periods[0].end_inferred is True


@pytest.mark.parametrize("payload", ["[]", "null", '{"events": [1]}', '{"timeAnchors": {}}'])
def test_replay_periods_cli_rejects_a_draft_that_is_not_draft_shaped(
    tmp_path: Path, payload: str
) -> None:
    draft = tmp_path / "draft.json"
    draft.write_text(payload, encoding="utf-8")

    status = cli_main(
        ["replay-periods", "--draft", str(draft), "--draft-out", str(tmp_path / "out.json")]
    )

    assert status == 2


def test_replay_periods_cli_rejects_one_file_for_both_outputs(tmp_path: Path) -> None:
    out = tmp_path / "out.json"
    args = ["replay-periods", "--draft", str(SYNTHETIC_DRAFT), "--draft-out", str(out)]

    status = cli_main([*args, "--json-out", str(tmp_path / "." / "out.json")])

    assert status == 2
    assert not out.exists()


@pytest.mark.parametrize("duration", [100.0006, 100.0004, 100.9999])
def test_rounded_inferred_period_end_stays_within_a_fractional_duration(duration: float) -> None:
    result = _segment([_anchor(99.0, START)], duration=duration)

    end = result.periods[0].end
    assert end.video_time_sec <= duration
    assert end.video_time_sec == pytest.approx(duration, abs=0.001)
    assert result.periods[0].active_sec > 0.0


@pytest.mark.parametrize(
    ("duration", "expected_end"),
    [(100.0009999999, 100.0), (100.001, 100.001), (100.0019999999999, 100.001), (100.0, 100.0)],
)
def test_inferred_period_end_never_rounds_past_a_duration_near_a_millisecond_boundary(
    duration: float, expected_end: float
) -> None:
    result = _segment([_anchor(99.0, START)], duration=duration)

    end = result.periods[0].end.video_time_sec
    assert end <= duration
    assert end == expected_end


def test_inferred_period_end_uses_later_evidence_when_the_duration_is_unknown(
    sample_context: AnalysisContext,
) -> None:
    event = _event(sample_context, 150.0)

    result = _segment([_anchor(100.0, START)], [event], duration=0.0)

    assert result.periods[0].end.video_time_sec == 150.0
    assert event.period_number == 1
    assert event.needs_review is False


def test_inferred_period_start_uses_the_first_evidence_when_the_duration_is_unknown(
    sample_context: AnalysisContext,
) -> None:
    events = [_event(sample_context, 300.0), _event(sample_context, 400.0)]

    result = _segment([], events, duration=0.0)

    period = result.periods[0]
    assert period.start_inferred is True
    assert period.start.video_time_sec == 300.0
    assert period.end.video_time_sec == 400.0
    assert [event.period_number for event in events] == [1, 1]
