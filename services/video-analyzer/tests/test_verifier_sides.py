"""Resolved sides handed to the verifier before verification (issue #176 review follow-up)."""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules, PeriodSegmenter
from video_analyzer.pipeline.orientation import (
    MatchOrientation,
    PeriodTimeline,
    annotate_events,
    resolve_match_orientation,
)
from video_analyzer.pipeline.orientation_stage import OrientationResolution, OrientationStage
from video_analyzer.pipeline.verifier_sides import MAX_UNVERIFIED_STARTS, VerifierSides
from video_analyzer.schemas.draft import TimeAnchorType

RULES = PeriodRules(
    periods_count=4,
    nominal_period_sec=480.0,
    period_start_lead_sec=15.0,
    breaks_sec=(120.0, 180.0, 120.0, 120.0),
)
DURATION_SEC = 2417.0
FIRST_HALF_LEFT = resolve_match_orientation(ends_swap_after_period=2, hint="left")


def _anchor(
    time_sec: float, period: int, kind: TimeAnchorType = TimeAnchorType.PERIOD_START
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(time_sec, period, kind, 0.9)


def _starts_only() -> list[Pass1AnchorCandidate]:
    """The layout from the review: four starts and no other period boundary."""
    return [_anchor(10.0, 1), _anchor(550.0, 2), _anchor(1100.0, 3), _anchor(1650.0, 4)]


def _v3_layout() -> list[Pass1AnchorCandidate]:
    end = TimeAnchorType.PERIOD_END
    return [
        _anchor(9.0, 1),
        _anchor(543.0, 1, end),
        _anchor(560.5, 2),
        _anchor(1156.5, 2, end),
        _anchor(1163.5, 3),
        _anchor(1784.5, 3, end),
        _anchor(1799.0, 4),
        _anchor(2404.5, 4, end),
    ]


def _final_side(
    anchors: list[Pass1AnchorCandidate],
    dropped_starts: tuple[float, ...],
    event: Pass1EventCandidate,
    orientation: MatchOrientation,
) -> str | None:
    """Defended side after verification drops ``dropped_starts`` and segmentation re-runs."""
    kept = [
        replace(anchor)
        for anchor in anchors
        if not (
            anchor.type == TimeAnchorType.PERIOD_START and anchor.video_time_sec in dropped_starts
        )
    ]
    probe = replace(event, review_reasons=list(event.review_reasons))
    result = PeriodSegmenter(RULES).segment(kept, [probe], DURATION_SEC)
    if not result.periods:
        return None
    return orientation.defended_side(probe.period_number)


# ------------------------------------------------------------------ review regression


def test_two_dropped_starts_move_the_save_into_the_first_half() -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0)

    final = _final_side(_starts_only(), (1100.0, 1650.0), save, FIRST_HALF_LEFT)

    # Provisionally the Save is in period 4 (defends RIGHT); after both drops it is period 2.
    assert final == "left"
    assert FIRST_HALF_LEFT.defended_side(4) == "right"


def test_a_side_that_two_dropped_starts_can_change_is_withheld() -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0, attack_direction="right")
    sides = VerifierSides.build(_starts_only(), [save], RULES, DURATION_SEC)
    assert sides is not None

    annotate_events([save], FIRST_HALF_LEFT, sides)

    assert save.orientation_defended_side is None
    assert save.orientation_period_number is None
    assert save.effective_attack_direction() == "right"  # Pass 1 fallback for the verifier


# ------------------------------------------------------------------ guarantee


@pytest.mark.parametrize("layout", [_starts_only, _v3_layout], ids=["starts_only", "v3"])
def test_every_given_side_matches_every_verification_outcome(layout) -> None:
    anchors = layout()
    context = make_context()
    events = [make_candidate(context, "Save", time_sec=float(t)) for t in range(20, 2400, 60)]
    sides = VerifierSides.build(anchors, events, RULES, DURATION_SEC)
    assert sides is not None
    starts = [a.video_time_sec for a in anchors if a.type == TimeAnchorType.PERIOD_START]

    mismatches = []
    for event in events:
        given = sides.stable_defended_side(event.video_time_sec, FIRST_HALF_LEFT)
        if given is None:
            continue
        for count in range(len(starts) + 1):
            for dropped in combinations(starts, count):
                final = _final_side(anchors, dropped, event, FIRST_HALF_LEFT)
                if final is not None and final != given:
                    mismatches.append((event.video_time_sec, dropped, given, final))

    assert mismatches == []


def test_period_ends_keep_both_halves_resolved_for_the_verifier() -> None:
    sides = VerifierSides.build(_v3_layout(), [], RULES, DURATION_SEC)
    assert sides is not None

    assert sides.stable_defended_side(300.0, FIRST_HALF_LEFT) == "left"
    assert sides.stable_defended_side(2200.0, FIRST_HALF_LEFT) == "right"
    assert sides.period_at(2200.0) == 4


def test_scenarios_never_mutate_the_candidates() -> None:
    anchors = _starts_only()
    event = make_candidate(make_context(), "Save", time_sec=3000.0)  # outside every period

    VerifierSides.build(anchors, [event], RULES, DURATION_SEC)

    assert [a.period_number for a in anchors] == [1, 2, 3, 4]
    assert event.review_reasons == []
    assert event.period_number == 1


def test_too_many_starts_give_the_verifier_no_side() -> None:
    anchors = [_anchor(10.0 + 600.0 * n, n + 1) for n in range(MAX_UNVERIFIED_STARTS + 1)]

    assert VerifierSides.build(anchors, [], RULES, 10_000.0) is None


def test_baseline_scenario_is_required() -> None:
    with pytest.raises(ValueError, match="baseline"):
        VerifierSides([])


# ------------------------------------------------------------------ stage


def _resolution(
    orientation: MatchOrientation, timeline: PeriodTimeline | None
) -> OrientationResolution:
    return OrientationResolution(orientation=orientation, timeline=timeline)


def test_stage_gives_no_sides_for_an_implausible_timeline() -> None:
    sides = OrientationStage.verifier_sides(
        _resolution(FIRST_HALF_LEFT, None), _v3_layout(), [], RULES, DURATION_SEC
    )

    assert sides is None


def test_stage_gives_no_sides_while_the_orientation_is_unresolved() -> None:
    timeline = PeriodTimeline.from_anchors(_v3_layout())

    sides = OrientationStage.verifier_sides(
        _resolution(MatchOrientation.unresolved(2), timeline),
        _v3_layout(),
        [],
        RULES,
        DURATION_SEC,
    )

    assert sides is None


def test_stage_builds_sides_for_a_resolved_orientation() -> None:
    timeline = PeriodTimeline.from_anchors(_v3_layout())

    sides = OrientationStage.verifier_sides(
        _resolution(FIRST_HALF_LEFT, timeline), _v3_layout(), [], RULES, DURATION_SEC
    )

    assert sides is not None
    assert sides.stable_defended_side(600.0, FIRST_HALF_LEFT) == "left"
