"""Stoppage duration plausibility, orphan-start recovery and the clean-time replica (#177)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from video_analyzer.eval.anchor_replay import replay_anchor_refinement
from video_analyzer.eval.period_replay import (
    draft_event_candidate,
    replay_period_segmentation,
    rules_for_replay,
)
from video_analyzer.eval.schema import FullMatchGroundTruth, parse_labels
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PeriodSegmenter, clean_active_seconds
from video_analyzer.pass1.stoppage_plausibility import (
    STOPPAGE_END_INFERRED,
    STOPPAGE_END_POSSIBLY_EARLY,
    STOPPAGE_TOO_SHORT,
    StoppageRules,
    close_orphaned_stoppage_starts,
    enforce_stoppage_plausibility,
)
from video_analyzer.pipeline.anchor_refinement import refine_segmented_anchors
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import DefaultProfile, WaterPoloProfile

START = TimeAnchorType.PERIOD_START
END = TimeAnchorType.PERIOD_END
STOP = TimeAnchorType.STOPPAGE_START
RESUME = TimeAnchorType.STOPPAGE_END

PROFILE = WaterPoloProfile()
RULES = StoppageRules.for_profile(PROFILE)

# Stoppage pairs that survived verification in the v3 draft.
V3_PAIRS = (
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
V3_FAKE_PAIRS = ((1012.0, 1017.0), (1119.0, 1125.0))
# v3 pairs whose start matches a ground-truth StoppageStart.
V3_REAL_PAIRS = tuple(pair for pair in V3_PAIRS if pair not in V3_FAKE_PAIRS)

# Ground-truth v3 periods: sprint whistle, first ball touch, period end; and the stoppages.
GT_PERIODS = (
    (9.0, 16.0, 543.0),
    (560.5, 567.5, 1156.5),
    (1163.5, 1171.0, 1784.5),
    (1799.0, 1807.0, 2404.5),
)
GT_STOPPAGES = (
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


def _anchor(time_sec: float, anchor_type: TimeAnchorType, period: int = 1) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=period,
        type=anchor_type,
        confidence=0.9,
        evidence="Pass 1 evidence.",
        verified=True,
    )


def _sprint(time_sec: float) -> Pass1EventCandidate:
    return draft_event_candidate(
        {
            "videoTimeSec": time_sec,
            "eventDefinitionId": str(wp.SPRINT_WON),
            "eventName": "Sprint Won",
        }
    )


def _pairs(anchors: list[Pass1AnchorCandidate]) -> list[tuple[float, float]]:
    stoppages = sorted(
        (a for a in anchors if a.type in (STOP, RESUME)), key=lambda a: a.video_time_sec
    )
    return [
        (first.video_time_sec, second.video_time_sec)
        for first, second in zip(stoppages, stoppages[1:], strict=False)
        if first.type == STOP and second.type == RESUME
    ]


def _v3_anchors() -> list[Pass1AnchorCandidate]:
    anchors = [_anchor(9.0, START), _anchor(1784.5, END)]
    for stop, resume in V3_PAIRS:
        anchors += [_anchor(stop, STOP), _anchor(resume, RESUME)]
    return anchors


# ----------------------------------------------------------------------------- plausibility


def test_v3_fake_pairs_are_dropped_and_every_real_pair_is_kept() -> None:
    result = enforce_stoppage_plausibility(_v3_anchors(), RULES)

    kept = _pairs(result.anchors)
    assert [pair for pair in V3_FAKE_PAIRS if pair in kept] == []
    assert kept == list(V3_REAL_PAIRS)
    assert len(result.dropped) == 4
    assert sum(STOPPAGE_TOO_SHORT in warning for warning in result.warnings) == 2


def test_v3_short_but_real_pair_is_kept_and_flagged_possibly_early() -> None:
    result = enforce_stoppage_plausibility(_v3_anchors(), RULES)

    end = next(a for a in result.anchors if a.type == RESUME and a.video_time_sec == 1454.0)
    assert end.needs_review is True
    assert STOPPAGE_END_POSSIBLY_EARLY in (end.evidence or "")
    assert (end.evidence or "").startswith("Pass 1 evidence.")
    assert end in result.flagged


def test_duration_thresholds_are_inclusive_lower_bounds() -> None:
    anchors = [
        _anchor(100.0, STOP),
        _anchor(107.0, RESUME),
        _anchor(200.0, STOP),
        _anchor(215.0, RESUME),
    ]

    result = enforce_stoppage_plausibility(anchors, RULES)

    assert result.dropped == []
    assert [a.video_time_sec for a in result.flagged] == [107.0]
    assert anchors[3].needs_review is False


def test_pairs_never_span_two_periods() -> None:
    anchors = [_anchor(100.0, STOP, period=1), _anchor(103.0, RESUME, period=2)]

    result = enforce_stoppage_plausibility(anchors, RULES)

    assert result.anchors == anchors
    assert result.dropped == []


def test_disabled_rules_keep_every_pair_unflagged() -> None:
    anchors = _v3_anchors()

    result = enforce_stoppage_plausibility(anchors, StoppageRules.for_profile(DefaultProfile()))

    assert result.anchors == anchors
    assert result.flagged == []


# ----------------------------------------------------------------------------- orphan starts


def test_v3_start_at_1384_is_retained_when_its_end_is_dropped() -> None:
    # The verifier dropped the StoppageEnd at 1390.0; the start at 1384.0 is exact.
    start = _anchor(1384.0, STOP)
    anchors = [start, _anchor(1415.0, STOP), _anchor(1427.0, RESUME), _anchor(1784.5, END)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES)

    assert start in kept
    assert start.needs_review is True
    inferred = next(a for a in kept if a.type == RESUME and a.video_time_sec < 1415.0)
    assert inferred.video_time_sec == 1399.0
    assert inferred.needs_review is True
    assert STOPPAGE_END_INFERRED in (inferred.evidence or "")
    assert any(STOPPAGE_END_INFERRED in warning for warning in warnings)


def test_inferred_end_stays_before_the_next_anchor() -> None:
    anchors = [_anchor(100.0, STOP), _anchor(110.0, STOP), _anchor(130.0, RESUME)]

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES)

    assert _pairs(kept) == [(100.0, 109.5), (110.0, 130.0)]


def test_contradicted_start_without_room_for_a_stoppage_is_pruned() -> None:
    anchors = [_anchor(100.0, STOP), _anchor(105.0, STOP), _anchor(130.0, RESUME)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES)

    assert [a.video_time_sec for a in kept] == [105.0, 130.0]
    assert any("no plausible stoppage fits" in warning for warning in warnings)


def test_profile_without_inferred_duration_prunes_the_start_as_before() -> None:
    anchors = [_anchor(100.0, STOP), _anchor(150.0, STOP), _anchor(170.0, RESUME)]

    kept, _ = close_orphaned_stoppage_starts(anchors, StoppageRules.for_profile(DefaultProfile()))

    assert [a.video_time_sec for a in kept] == [150.0, 170.0]


def test_trailing_start_whose_end_was_dropped_gets_an_inferred_end() -> None:
    start = _anchor(100.0, STOP)
    dropped = _anchor(104.0, RESUME)
    anchors = [_anchor(50.0, STOP), _anchor(70.0, RESUME), start, _anchor(543.0, END)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES, [dropped])

    assert _pairs(kept) == [(50.0, 70.0), (100.0, 115.0)]
    assert start.needs_review is True
    assert any(STOPPAGE_END_INFERRED in warning for warning in warnings)


def test_trailing_start_without_a_dropped_end_stays_open() -> None:
    anchors = [_anchor(100.0, STOP)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES, [])

    assert kept == anchors
    assert warnings == []


def test_dropped_end_of_another_period_does_not_close_a_trailing_start() -> None:
    anchors = [_anchor(100.0, STOP, period=1)]
    dropped = _anchor(104.0, RESUME, period=2)

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES, [dropped])

    assert kept == anchors


def test_trailing_start_too_close_to_the_period_end_is_pruned() -> None:
    anchors = [_anchor(540.0, STOP), _anchor(543.0, END)]
    dropped = _anchor(542.0, RESUME)

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES, [dropped])

    assert [a.type for a in kept] == [END]


def test_inferred_end_is_capped_at_the_next_period_start_without_a_period_end() -> None:
    start = _anchor(500.0, STOP, period=1)
    anchors = [_anchor(9.0, START, period=1), start, _anchor(510.0, START, period=2)]
    dropped = _anchor(504.0, RESUME, period=1)

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES, [dropped])

    inferred = next(a for a in kept if a.type == RESUME)
    assert inferred.video_time_sec == 509.5
    assert inferred.period_number == 1


def test_start_without_room_before_the_next_period_start_is_pruned() -> None:
    start = _anchor(500.0, STOP, period=1)
    anchors = [start, _anchor(505.0, START, period=2)]
    dropped = _anchor(504.0, RESUME, period=1)

    kept, _ = close_orphaned_stoppage_starts(anchors, RULES, [dropped])

    assert start not in kept
    assert [a.type for a in kept] == [START]


def test_disabled_inference_keeps_a_trailing_start_open_after_its_end_was_dropped() -> None:
    start = _anchor(100.0, STOP)
    dropped = _anchor(104.0, RESUME)

    kept, warnings = close_orphaned_stoppage_starts(
        [start], StoppageRules.for_profile(DefaultProfile()), [dropped]
    )

    assert kept == [start]
    assert warnings == []


def test_well_formed_pairs_get_no_inferred_end() -> None:
    anchors = [_anchor(100.0, STOP), _anchor(120.0, RESUME)]

    kept, warnings = close_orphaned_stoppage_starts(anchors, RULES)

    assert kept == anchors
    assert warnings == []


# ----------------------------------------------------------------------------- clean time


def test_sql_clean_time_replica_on_ground_truth_anchors_after_refinement() -> None:
    rules = rules_for_replay(PROFILE, periods_count=4, period_minutes=8.0)
    anchors: list[Pass1AnchorCandidate] = []
    sprints = []
    for number, ((whistle, touch, end), stoppages) in enumerate(
        zip(GT_PERIODS, GT_STOPPAGES, strict=True), 1
    ):
        anchors += [_anchor(whistle, START, number), _anchor(end, END, number)]
        sprints.append(_sprint(touch))
        for stop, resume in stoppages:
            anchors += [_anchor(stop, STOP, number), _anchor(resume, RESUME, number)]
    segmented = PeriodSegmenter(rules).segment(anchors, sprints, 2410.0)

    refinement = refine_segmented_anchors(segmented.anchors, segmented.events, PROFILE)

    assert refinement.plausibility.dropped == []
    assert refinement.plausibility.flagged == []
    starts = [a.video_time_sec for a in refinement.anchors if a.type == START]
    assert starts == [touch for _, touch, _ in GT_PERIODS]
    active = {
        number: clean_active_seconds(a for a in refinement.anchors if a.period_number == number)
        for number in range(1, 5)
    }
    assert active[1] == pytest.approx(478.0)
    assert round(rules.nominal_period_sec / active[1], 3) == pytest.approx(1.004)
    assert min(active.values()) > 0.0


def test_refinement_on_v3_anchors_keeps_active_time_in_every_period() -> None:
    rules = rules_for_replay(PROFILE, periods_count=4, period_minutes=8.0)
    anchors = [*_v3_anchors(), _anchor(2404.5, END, period=4)]
    segmented = PeriodSegmenter(rules).segment(anchors, [], 2410.0)

    refinement = refine_segmented_anchors(segmented.anchors, [], PROFILE)

    numbers = sorted({a.period_number for a in refinement.anchors})
    for number in numbers:
        period_anchors = [a for a in refinement.anchors if a.period_number == number]
        assert clean_active_seconds(period_anchors) > 0.0


V3_DRAFT = Path(__file__).resolve().parents[1] / "output" / "full_match_v3_draft.json"
FULL_MATCH_LABELS = (
    Path(__file__).resolve().parents[1] / "eval_labels" / "full_match_ground_truth.json"
)


@pytest.mark.skipif(
    not (V3_DRAFT.is_file() and FULL_MATCH_LABELS.is_file()),
    reason="local full-match draft and ground truth are not committed",
)
def test_anchor_replay_on_the_local_v3_draft_meets_the_issue_targets() -> None:
    truth = parse_labels(FULL_MATCH_LABELS.read_text(encoding="utf-8"))
    assert isinstance(truth, FullMatchGroundTruth)
    rules = rules_for_replay(PROFILE, periods_count=4, period_minutes=8.0)
    draft = json.loads(V3_DRAFT.read_text(encoding="utf-8"))
    segmented = replay_period_segmentation(draft, rules).draft

    replay = replay_anchor_refinement(segmented, PROFILE, truth)

    assert replay.dropped_stoppages == list(V3_FAKE_PAIRS)
    assert (1446.0, 1454.0) in replay.flagged_stoppages
    after = replay.mean_abs_error(after=True)
    assert after is not None
    assert after <= 2.0
    assert min(replay.active_sec_by_period.values()) > 0.0
