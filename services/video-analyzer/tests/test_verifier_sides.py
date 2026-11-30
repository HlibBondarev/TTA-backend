"""Resolved sides handed to the event verifier once the anchors are verified (#176, #181)."""

from __future__ import annotations

from dataclasses import replace
from itertools import combinations

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules, PeriodSegmenter
from video_analyzer.pipeline.orientation import (
    MatchOrientation,
    annotate_events,
    resolve_match_orientation,
)
from video_analyzer.pipeline.orientation_stage import OrientationResolution, OrientationStage
from video_analyzer.pipeline.verifier_sides import VerifierSides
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
    return Pass1AnchorCandidate(time_sec, period, kind, 0.9, verified=True)


def _starts_only() -> list[Pass1AnchorCandidate]:
    """Four verified starts and no other period boundary."""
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
    evidence: list[Pass1EventCandidate],
    event: Pass1EventCandidate,
    orientation: MatchOrientation,
) -> str | None:
    """Defended side of ``event`` after the final segmentation with ``evidence`` kept."""
    copies = [replace(anchor) for anchor in anchors]
    probe = replace(event, review_reasons=list(event.review_reasons))
    others = [replace(e, review_reasons=list(e.review_reasons)) for e in evidence if e is not event]
    result = PeriodSegmenter(RULES).segment(copies, [probe, *others], DURATION_SEC)
    if not result.periods:
        return None
    return orientation.defended_side(probe.period_number)


# ------------------------------------------------------------------ after anchor verification


def test_verified_starts_give_the_second_half_its_swapped_side() -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0, attack_direction="left")
    sides = VerifierSides.after_anchor_verification(_starts_only(), [save], RULES, DURATION_SEC)

    annotate_events([save], FIRST_HALF_LEFT, sides)

    # Before #181 this side was withheld because verification could still drop the starts.
    assert save.orientation_period_number == 4
    assert save.orientation_defended_side == "right"


@pytest.mark.parametrize("layout", [_starts_only, _v3_layout], ids=["starts_only", "v3"])
def test_every_given_side_matches_the_final_segmentation(layout) -> None:
    anchors = layout()
    context = make_context()
    events = [make_candidate(context, "Save", time_sec=float(t)) for t in range(20, 2400, 60)]
    sides = VerifierSides.after_anchor_verification(anchors, events, RULES, DURATION_SEC)

    mismatches = []
    for event in events:
        given = sides.stable_defended_side(event.video_time_sec, FIRST_HALF_LEFT)
        if given is None:
            continue
        for count in (0, 1, len(events) - 1):
            for dropped in combinations(range(len(events)), count):
                kept = [e for index, e in enumerate(events) if index not in dropped]
                final = _final_side(anchors, kept, event, FIRST_HALF_LEFT)
                if final is not None and final != given:
                    mismatches.append((event.video_time_sec, dropped, given, final))

    assert mismatches == []


def test_period_ends_keep_both_halves_resolved_for_the_verifier() -> None:
    sides = VerifierSides.after_anchor_verification(_v3_layout(), [], RULES, DURATION_SEC)

    assert sides.stable_defended_side(300.0, FIRST_HALF_LEFT) == "left"
    assert sides.stable_defended_side(2200.0, FIRST_HALF_LEFT) == "right"
    assert sides.period_at(2200.0) == 4


def test_scenarios_never_mutate_the_candidates() -> None:
    anchors = _starts_only()
    event = make_candidate(make_context(), "Save", time_sec=3000.0)  # outside every period

    VerifierSides.after_anchor_verification(anchors, [event], RULES, DURATION_SEC)

    assert [a.period_number for a in anchors] == [1, 2, 3, 4]
    assert event.review_reasons == []
    assert event.period_number == 1


def test_baseline_scenario_is_required() -> None:
    with pytest.raises(ValueError, match="baseline"):
        VerifierSides([])


# ------------------------------------------------------------------ stage


def _resolution(orientation: MatchOrientation) -> OrientationResolution:
    return OrientationResolution(orientation=orientation, timeline=None)


def test_stage_gives_no_sides_while_the_orientation_is_unresolved() -> None:
    sides = OrientationStage.event_verifier_sides(
        _resolution(MatchOrientation.unresolved(2)), _v3_layout(), [], RULES, DURATION_SEC
    )

    assert sides is None


def test_stage_places_events_on_the_verified_anchors_even_after_an_implausible_timeline() -> None:
    # The provisional timeline was implausible (no timeline), but the anchors are verified now.
    sides = OrientationStage.event_verifier_sides(
        _resolution(FIRST_HALF_LEFT), _v3_layout(), [], RULES, DURATION_SEC
    )

    assert sides is not None
    assert sides.stable_defended_side(600.0, FIRST_HALF_LEFT) == "left"
    assert sides.stable_defended_side(1900.0, FIRST_HALF_LEFT) == "right"
