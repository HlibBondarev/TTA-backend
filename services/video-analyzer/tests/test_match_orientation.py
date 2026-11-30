"""Match-level goal orientation: hint path, end-swap rule and resolution order (issue #176)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.orientation import (
    MatchOrientation,
    OrientationSource,
    PeriodSideObservation,
    PeriodTimeline,
    annotate_events,
    as_goal_side,
    pass1_observations,
    resolve_match_orientation,
)
from video_analyzer.pipeline.orientation_stage import OrientationStage
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import RuntimeHints
from video_analyzer.sport.profile import DefaultProfile, WaterPoloProfile

WATER_POLO_SWAP = WaterPoloProfile().ends_swap_after_period


# ------------------------------------------------------------------ profile rule


def test_water_polo_teams_swap_ends_after_period_two() -> None:
    assert WATER_POLO_SWAP == 2


def test_default_profile_never_swaps_ends() -> None:
    assert DefaultProfile().ends_swap_after_period is None


def test_default_profile_has_no_side_dependent_events() -> None:
    assert dict(DefaultProfile().goal_side_rules) == {}


# ------------------------------------------------------------------ hint path


@pytest.mark.parametrize(
    ("hint", "first_half", "second_half"),
    [("left", "left", "right"), ("right", "right", "left")],
)
@pytest.mark.parametrize("period", [1, 2, 3, 4])
def test_runtime_hint_is_authoritative_for_both_values_and_both_halves(
    hint: str, first_half: str, second_half: str, period: int
) -> None:
    orientation = resolve_match_orientation(ends_swap_after_period=WATER_POLO_SWAP, hint=hint)

    expected = first_half if period <= 2 else second_half
    assert orientation.source == OrientationSource.RUNTIME_HINT
    assert orientation.confidence == pytest.approx(1.0)
    assert orientation.defended_side(period) == expected
    assert orientation.attacked_side(period) != expected


def test_runtime_hint_overrides_contradicting_lineup_and_pass1_evidence() -> None:
    contradicting = [PeriodSideObservation(1, "right", 1.0) for _ in range(4)]

    orientation = resolve_match_orientation(
        ends_swap_after_period=WATER_POLO_SWAP,
        hint="left",
        lineup=contradicting,
        pass1=contradicting,
    )

    assert orientation.period1_defended_side == "left"
    assert orientation.source == OrientationSource.RUNTIME_HINT


def test_runtime_hint_is_part_of_the_api_contract() -> None:
    hints = RuntimeHints.model_validate({"period1DefendedSide": "right"})

    assert hints.period1_defended_side == "right"


def test_runtime_hint_rejects_unknown_sides() -> None:
    with pytest.raises(ValueError, match="period1DefendedSide|period1_defended_side"):
        RuntimeHints.model_validate({"period1DefendedSide": "north"})


def test_swap_rule_applies_to_overtime_periods() -> None:
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")

    assert orientation.defended_side(5) == "right"


def test_without_a_swap_rule_every_period_keeps_period_one_side() -> None:
    orientation = resolve_match_orientation(ends_swap_after_period=None, hint="right")

    assert [orientation.defended_side(n) for n in (1, 2, 3, 4)] == ["right"] * 4


def test_unresolved_orientation_has_no_sides() -> None:
    orientation = MatchOrientation.unresolved(WATER_POLO_SWAP)

    assert orientation.is_resolved is False
    assert orientation.defended_side(1) is None
    assert orientation.attacked_side(3) is None


@pytest.mark.parametrize(("raw", "expected"), [("LEFT", "left"), (" right ", "right")])
def test_as_goal_side_normalizes_case_and_spaces(raw: str, expected: str) -> None:
    assert as_goal_side(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "unknown", "center"])
def test_as_goal_side_rejects_non_sides(raw: str | None) -> None:
    assert as_goal_side(raw) is None


# ------------------------------------------------------------------ line-up resolution


def test_lineup_periods_are_combined_under_the_swap_rule() -> None:
    lineup = [
        PeriodSideObservation(1, "left", 0.53),
        PeriodSideObservation(2, "right", 0.20),  # weak and wrong, outvoted
        PeriodSideObservation(3, "right", 0.89),
        PeriodSideObservation(4, "right", 0.24),
    ]

    orientation = resolve_match_orientation(ends_swap_after_period=WATER_POLO_SWAP, lineup=lineup)

    assert orientation.source == OrientationSource.SPRINT_LINEUP
    assert [orientation.defended_side(n) for n in (1, 2, 3, 4)] == [
        "left",
        "left",
        "right",
        "right",
    ]
    assert orientation.confidence == pytest.approx((0.53 - 0.20 + 0.89 + 0.24) / 1.86)


def test_second_half_lineup_alone_resolves_period_one() -> None:
    orientation = resolve_match_orientation(
        ends_swap_after_period=WATER_POLO_SWAP,
        lineup=[PeriodSideObservation(3, "right", 0.9)],
    )

    assert orientation.period1_defended_side == "left"


def test_lineup_tie_is_broken_by_pass1_directions() -> None:
    tie = [PeriodSideObservation(1, "left", 0.5), PeriodSideObservation(2, "right", 0.5)]
    pass1 = [PeriodSideObservation(3, "left", 1.0)]

    orientation = resolve_match_orientation(
        ends_swap_after_period=WATER_POLO_SWAP, lineup=tie, pass1=pass1
    )

    assert orientation.source == OrientationSource.PASS1_TIE_BREAK
    assert orientation.period1_defended_side == "right"
    assert orientation.confidence <= 0.5


def test_unbroken_lineup_tie_stays_unresolved() -> None:
    tie = [PeriodSideObservation(1, "left", 0.5), PeriodSideObservation(1, "right", 0.5)]

    orientation = resolve_match_orientation(ends_swap_after_period=WATER_POLO_SWAP, lineup=tie)

    assert orientation.source == OrientationSource.UNRESOLVED


def test_non_finite_and_negative_weights_do_not_vote() -> None:
    lineup = [
        PeriodSideObservation(1, "right", float("nan")),
        PeriodSideObservation(1, "right", -3.0),
        PeriodSideObservation(1, "left", 0.4),
    ]

    orientation = resolve_match_orientation(ends_swap_after_period=WATER_POLO_SWAP, lineup=lineup)

    assert orientation.period1_defended_side == "left"
    assert orientation.confidence == pytest.approx(1.0)


# ------------------------------------------------------------------ voting regression


def _v3_per_event_votes() -> list[PeriodSideObservation]:
    """The v3 joint vote with the swap built in: 21 votes for RIGHT against 17 for LEFT.

    The coach labels say period 1 defends LEFT, so a label vote picks the wrong side.
    """
    right = [
        PeriodSideObservation(1 + (n % 4), "right" if n % 4 < 2 else "left") for n in range(21)
    ]
    left = [PeriodSideObservation(1 + (n % 4), "left" if n % 4 < 2 else "right") for n in range(17)]
    return right + left


def test_v3_vote_fixture_really_favours_the_wrong_side() -> None:
    votes = [vote.period1_side(WATER_POLO_SWAP) for vote in _v3_per_event_votes()]

    assert votes.count("right") == 21
    assert votes.count("left") == 17


def test_per_event_votes_alone_never_decide_the_orientation() -> None:
    orientation = resolve_match_orientation(
        ends_swap_after_period=WATER_POLO_SWAP, pass1=_v3_per_event_votes()
    )

    assert orientation.is_resolved is False
    assert orientation.source == OrientationSource.UNRESOLVED


def test_lineup_evidence_beats_a_per_event_majority() -> None:
    orientation = resolve_match_orientation(
        ends_swap_after_period=WATER_POLO_SWAP,
        lineup=[PeriodSideObservation(1, "left", 0.2)],
        pass1=_v3_per_event_votes(),
    )

    assert orientation.period1_defended_side == "left"
    assert orientation.source == OrientationSource.SPRINT_LINEUP


# ------------------------------------------------------------------ timeline


def _start(time_sec: float, period: int) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_sec,
        period_number=period,
        type=TimeAnchorType.PERIOD_START,
        confidence=0.9,
    )


def _timeline() -> PeriodTimeline:
    anchors = [_start(1163.5, 3), _start(9.0, 1), _start(560.5, 2), _start(1799.0, 4)]
    end = Pass1AnchorCandidate(
        video_time_sec=543.0, period_number=1, type=TimeAnchorType.PERIOD_END, confidence=0.9
    )
    return PeriodTimeline.from_anchors([*anchors, end], lead_sec=15.0)


@pytest.mark.parametrize(
    ("time_sec", "period"),
    [(0.0, 1), (300.0, 1), (550.0, 2), (1150.0, 3), (1798.0, 4), (2400.0, 4)],
)
def test_timeline_places_moments_by_period_start_and_lead(time_sec: float, period: int) -> None:
    assert _timeline().period_at(time_sec) == period


def test_timeline_without_starts_cannot_place_moments() -> None:
    assert PeriodTimeline.from_anchors([]).period_at(10.0) is None


def test_pass1_observations_map_chunk_directions_to_defended_sides() -> None:
    observations = pass1_observations(
        [(0.0, "right"), (600.0, "unknown"), (1200.0, "right")], _timeline()
    )

    assert observations == [
        PeriodSideObservation(1, "left"),
        PeriodSideObservation(3, "left"),
    ]


def test_annotate_events_gives_the_verifier_a_side_no_dropped_start_can_change() -> None:
    context = make_context()
    event = make_candidate(context, "Save", time_sec=2000.0)  # period 4
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")

    annotate_events([event], orientation, _timeline())

    assert event.orientation_period_number == 4
    assert event.orientation_defended_side == "right"
    assert event.effective_attack_direction() == "left"


def test_annotate_events_withholds_a_side_that_hinges_on_one_unverified_start() -> None:
    context = make_context()
    event = make_candidate(context, "Save", time_sec=1300.0, attack_direction="right")
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")

    annotate_events([event], orientation, _timeline())

    # Dropping the 1163.5 s start would put the Save in period 2 (defends LEFT).
    assert event.orientation_defended_side is None
    assert event.orientation_period_number is None
    assert event.effective_attack_direction() == "right"


def test_annotate_events_uses_the_segmented_period_afterwards() -> None:
    context = make_context()
    event = make_candidate(context, "Save", time_sec=10.0)
    event.period_number = 4

    annotate_events([event], resolve_match_orientation(ends_swap_after_period=2, hint="left"))

    assert event.orientation_defended_side == "right"


def test_unresolved_annotation_keeps_the_pass1_direction() -> None:
    context = make_context()
    event = make_candidate(context, "Save", attack_direction="right")

    annotate_events([event], MatchOrientation.unresolved(2))

    assert event.orientation_defended_side is None
    assert event.effective_attack_direction() == "right"


# ------------------------------------------------------------------ provisional timeline guard


def test_real_period_starts_form_a_plausible_timeline() -> None:
    assert _timeline().is_plausible(480.0) is True


def test_a_false_start_makes_the_provisional_timeline_implausible() -> None:
    # A false start at 300 s pushes the real 600 s start to provisional period 3, which would
    # give a period-2 Save the second-half side before verification drops the false start.
    timeline = PeriodTimeline.from_anchors([_start(9.0, 1), _start(300.0, 2), _start(600.0, 3)])

    assert timeline.is_plausible(480.0) is False


def test_starts_numbered_out_of_time_order_are_implausible() -> None:
    timeline = PeriodTimeline.from_anchors([_start(9.0, 2), _start(600.0, 1)])

    assert timeline.is_plausible(480.0) is False


def _stage_resolution(anchors: list[Pass1AnchorCandidate], hint: str | None):
    context = make_context(
        hints=RuntimeHints(
            tracked_cap_color_hint="white",
            opponent_cap_color_hint="blue",
            period1_defended_side=hint,
        )
    )
    stage = OrientationStage(ffmpeg_client=None)  # type: ignore[arg-type]
    return stage.resolve(context, [], anchors, Path("missing.mp4"), PeriodRules())


def test_implausible_timeline_withholds_verifier_sides_but_keeps_the_hint() -> None:
    resolution = _stage_resolution([_start(9.0, 1), _start(300.0, 2), _start(600.0, 3)], "left")

    assert resolution.timeline is None
    assert resolution.orientation.period1_defended_side == "left"
    assert len(resolution.warnings) == 1


def test_implausible_timeline_never_reads_lineups() -> None:
    resolution = _stage_resolution([_start(9.0, 1), _start(300.0, 2)], None)

    assert resolution.orientation.is_resolved is False


def test_plausible_timeline_is_handed_to_the_verifier() -> None:
    resolution = _stage_resolution([_start(9.0, 1), _start(560.5, 2)], "right")

    assert resolution.timeline is not None
    assert resolution.timeline.period_at(600.0) == 2


# ------------------------------------------------------------------ plausible false start


def _plausible_false_start_timeline() -> PeriodTimeline:
    """Starts at 10/550/1100 s pass the spacing check, but 1100 s is a false start."""
    return PeriodTimeline.from_anchors([_start(10.0, 1), _start(550.0, 2), _start(1100.0, 3)])


def test_plausible_false_start_passes_the_spacing_check() -> None:
    assert _plausible_false_start_timeline().is_plausible(480.0) is True


def test_side_near_a_plausible_false_start_is_withheld_from_the_verifier() -> None:
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")

    side = _plausible_false_start_timeline().stable_defended_side(1120.0, orientation)

    assert side is None


def test_side_matches_the_segmentation_after_the_false_start_is_dropped() -> None:
    orientation = resolve_match_orientation(ends_swap_after_period=2, hint="left")
    timeline = _plausible_false_start_timeline()
    verified = timeline.without_start(2)  # verification drops the 1100 s start

    given = timeline.stable_defended_side(600.0, orientation)

    assert given == orientation.defended_side(verified.period_at(600.0) or 0)
    assert given == "left"


def test_without_start_renumbers_the_later_periods() -> None:
    timeline = _plausible_false_start_timeline().without_start(1)

    assert timeline.starts == ((10.0, 1), (1100.0, 2))
