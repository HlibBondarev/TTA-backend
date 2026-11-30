"""Deterministic polarity repair against the match orientation (issue #176)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from tests.support import make_candidate, make_context
from video_analyzer.pass1.dead_time_filter import is_dead_time_event
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pipeline.orientation import (
    ORIENTATION_UNRESOLVED,
    MatchOrientation,
    resolve_match_orientation,
)
from video_analyzer.pipeline.orientation_stage import apply_orientation
from video_analyzer.pipeline.polarity_repair import (
    COUNTERPART_MISSING_REASON,
    DROP_REASON,
    POLARITY_REPAIRED_REASON,
    RELABEL_REASON,
    TWIN_REASON,
    PolarityRepairer,
    flag_side_dependent_events,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext
from video_analyzer.sport.profile import DefaultProfile

# Short names of the sample catalog, mapped to (name, is_positive).
_DEFINITIONS = {
    "G": ("Goal", True),
    "GC": ("Goal", False),
    "SOG": ("Shot on Goal", True),
    "ASV": ("Save", True),
    "MS": ("Missed Shot", False),
    "ST": ("Steal", True),
}
FIRST_HALF_LEFT = resolve_match_orientation(ends_swap_after_period=2, hint="left")


@pytest.fixture
def context() -> AnalysisContext:
    return make_context()


def _event(
    context: AnalysisContext, code: str, zone: str | None, period: int = 1, time_sec: float = 20.0
) -> Pass1EventCandidate:
    name, positive = _DEFINITIONS[code]
    event = make_candidate(context, name, positive, time_sec=time_sec, pool_zone_hint=zone)
    event.period_number = period
    return event


def _repairer(context: AnalysisContext) -> PolarityRepairer:
    return PolarityRepairer(context.profile, context.event_catalog, "white")


def _code(event: Pass1EventCandidate) -> str:
    return event.definition.short_name


# ------------------------------------------------------------------ single rules


@pytest.mark.parametrize(
    ("code", "zone", "period", "expected"),
    [
        ("ASV", "right_goal", 1, "SOG"),  # save at the attacked goal
        ("SOG", "left_goal", 2, "ASV"),  # shot at the defended goal
        ("G", "left_goal", 1, "GC"),  # goal into the defended goal
        ("GC", "right_goal", 2, "G"),  # conceded goal at the attacked goal
        ("ASV", "left_goal", 3, "SOG"),  # second half: the ends are swapped
        ("G", "right_goal", 4, "GC"),
    ],
)
def test_contradicting_events_are_relabelled_to_their_counterpart(
    context: AnalysisContext, code: str, zone: str, period: int, expected: str
) -> None:
    event = _event(context, code, zone, period)

    result = _repairer(context).repair([event], FIRST_HALF_LEFT)

    assert _code(result.events[0]) == expected
    assert result.repairs[0].action == "relabel"
    assert result.repairs[0].reason == RELABEL_REASON
    assert POLARITY_REPAIRED_REASON in event.review_reasons


@pytest.mark.parametrize(
    ("code", "zone", "period"),
    [
        ("ASV", "left_goal", 1),
        ("SOG", "right_attack_zone", 1),
        ("G", "left_attack", 3),
        ("GC", "right_goal", 4),
        ("MS", "left_goal", 4),
        ("ST", "left_goal", 1),  # not side-dependent
    ],
)
def test_consistent_or_side_free_events_are_kept(
    context: AnalysisContext, code: str, zone: str, period: int
) -> None:
    event = _event(context, code, zone, period)

    result = _repairer(context).repair([event], FIRST_HALF_LEFT)

    assert _code(result.events[0]) == code
    assert result.repairs == []
    assert event.needs_review is False


@pytest.mark.parametrize(
    "zone", ["tracked_goal", "opponent_goal_area", "center", None, "left_right"]
)
def test_relative_or_ambiguous_zones_never_trigger_a_repair(
    context: AnalysisContext, zone: str | None
) -> None:
    result = _repairer(context).repair([_event(context, "G", zone)], FIRST_HALF_LEFT)

    assert result.repairs == []


def test_missed_shot_at_the_tracked_teams_own_goal_is_dropped(context: AnalysisContext) -> None:
    event = _event(context, "MS", "right_attack", period=4)

    result = _repairer(context).repair([event], FIRST_HALF_LEFT)

    assert result.events == []
    assert result.repairs[0].action == "drop"
    assert result.repairs[0].reason == DROP_REASON
    assert result.repairs[0].defended_side == "right"


def test_actor_changing_relabel_clears_the_actor_box(context: AnalysisContext) -> None:
    event = _event(context, "G", "left_goal")

    _repairer(context).repair([event], FIRST_HALF_LEFT)

    assert event.actor_bbox_normalized is None
    assert event.cap_color_hint == "red"  # the tracked goalkeeper concedes


def test_missing_counterpart_flags_instead_of_relabelling(context: AnalysisContext) -> None:
    event = _event(context, "G", "left_goal")
    catalog = [d for d in context.event_catalog if d.short_name != "GC"]

    result = PolarityRepairer(context.profile, catalog).repair([event], FIRST_HALF_LEFT)

    assert _code(event) == "G"
    assert COUNTERPART_MISSING_REASON in event.review_reasons
    assert result.repairs == []


def test_unresolved_orientation_changes_nothing(context: AnalysisContext) -> None:
    event = _event(context, "G", "left_goal")

    result = _repairer(context).repair([event], MatchOrientation.unresolved(2))

    assert _code(result.events[0]) == "G"
    assert result.repairs == []


# ------------------------------------------------------------------ goal twins


def test_opposite_polarity_twins_keep_the_one_consistent_with_orientation(
    context: AnalysisContext,
) -> None:
    conceded = _event(context, "GC", "tracked_goal", period=2, time_sec=745.0)  # v3 e18
    scored = _event(context, "G", "left_goal", period=2, time_sec=745.0)  # v3 e19

    result = _repairer(context).repair([conceded, scored], FIRST_HALF_LEFT)

    assert result.events == [conceded]
    assert _code(conceded) == "GC"
    assert [r.reason for r in result.repairs] == [TWIN_REASON]


def test_twins_further_apart_than_one_second_are_not_twins(context: AnalysisContext) -> None:
    conceded = _event(context, "GC", "tracked_goal", period=2, time_sec=745.0)
    scored = _event(context, "G", "left_goal", period=2, time_sec=746.5)

    result = _repairer(context).repair([conceded, scored], FIRST_HALF_LEFT)

    assert [_code(e) for e in result.events] == ["GC", "GC"]  # the goal is relabelled instead
    assert [r.reason for r in result.repairs] == [RELABEL_REASON]


def test_twins_that_both_contradict_are_repaired_one_by_one(context: AnalysisContext) -> None:
    scored = _event(context, "G", "left_goal", time_sec=100.0)
    conceded = _event(context, "GC", "right_goal", time_sec=100.4)

    result = _repairer(context).repair([scored, conceded], FIRST_HALF_LEFT)

    assert [_code(e) for e in result.events] == ["GC", "G"]


# ------------------------------------------------------------------ v3 oracle rows


# (debugId, time, true period, Pass 1 label, absolute zone, expected label or None = dropped)
_V3_ROWS = [
    ("e09", 229.0, 1, "G", "left_goal", "GC"),
    ("e20", 802.0, 2, "G", "left_goal", "GC"),
    ("e36", 1485.0, 3, "G", "right_goal", "GC"),  # broken: the coach labelled a scored goal
    ("e39", 1560.0, 3, "ASV", "left_goal", "SOG"),
    ("e41", 1587.5, 3, "SOG", "right_goal", "ASV"),
    ("e44", 1660.0, 3, "ASV", "left_goal", "SOG"),
    ("e45", 1708.5, 3, "G", "left_goal", "G"),
    ("e46", 1756.5, 3, "ASV", "right_goal", "ASV"),
    ("e52", 1931.5, 4, "G", "right_goal", "GC"),
    ("e54", 1989.5, 4, "G", "right_goal", "GC"),
    ("e55", 2031.5, 4, "SOG", "left_goal", "SOG"),
    ("e59", 2188.5, 4, "SOG", "right_attack_zone", "ASV"),
    ("e61", 2268.0, 4, "GC", "tracked_goal_area", "GC"),
    ("e65", 2333.5, 4, "MS", "right_attack", None),
]


def test_v3_rows_are_repaired_as_the_oracle_replay_predicts(context: AnalysisContext) -> None:
    events = {
        debug_id: _event(context, code, zone, period, time_sec)
        for debug_id, time_sec, period, code, zone, _ in _V3_ROWS
    }

    result = _repairer(context).repair(list(events.values()), FIRST_HALF_LEFT)

    survivors = {id(event) for event in result.events}
    outcome = {
        debug_id: _code(event) if id(event) in survivors else None
        for debug_id, event in events.items()
    }
    assert outcome == {debug_id: expected for debug_id, *_, expected in _V3_ROWS}


# ------------------------------------------------------------------ unresolved and diagnostics


def test_unresolved_orientation_flags_side_dependent_events(context: AnalysisContext) -> None:
    events = [
        _event(context, "G", "left_goal"),
        _event(context, "ASV", "tracked_goal"),  # relative zone: nothing to decide
        _event(context, "ST", "left_goal"),  # not side-dependent
    ]

    flagged = flag_side_dependent_events(events, context.profile)

    assert flagged == 1
    assert ORIENTATION_UNRESOLVED in events[0].review_reasons
    assert events[1].needs_review is False
    assert events[2].needs_review is False


def test_apply_orientation_records_unresolved_diagnostics(context: AnalysisContext) -> None:
    events = [_event(context, "G", "left_goal")]

    finalization = apply_orientation(
        events,
        MatchOrientation.unresolved(2),
        context.profile,
        context.event_catalog,
        periods_count=4,
    )

    assert finalization.diagnostics is not None
    assert finalization.diagnostics.source == "unresolved"
    assert finalization.diagnostics.flagged_unresolved_event_count == 1
    assert finalization.warnings[0].startswith(ORIENTATION_UNRESOLVED)


def test_apply_orientation_records_every_repair(context: AnalysisContext) -> None:
    events = [_event(context, "G", "left_goal"), _event(context, "MS", "left_goal", period=1)]

    finalization = apply_orientation(
        events, FIRST_HALF_LEFT, context.profile, context.event_catalog, periods_count=4
    )

    diagnostics = finalization.diagnostics
    assert diagnostics is not None
    assert diagnostics.defended_side_by_period == {
        "1": "left",
        "2": "left",
        "3": "right",
        "4": "right",
    }
    assert [repair.action for repair in diagnostics.repairs] == ["relabel", "drop"]
    assert len(finalization.events) == 1


def test_apply_orientation_is_a_no_op_for_profiles_without_side_rules(
    context: AnalysisContext,
) -> None:
    events = [_event(context, "G", "left_goal")]

    finalization = apply_orientation(
        events, FIRST_HALF_LEFT, DefaultProfile(), context.event_catalog, periods_count=4
    )

    assert finalization.diagnostics is None
    assert _code(finalization.events[0]) == "G"


# ------------------------------------------------------------------ twins and dead time


def test_twin_is_not_dropped_for_a_twin_lost_in_dead_time(context: AnalysisContext) -> None:
    scored = _event(context, "G", "left_goal", period=2, time_sec=745.0)  # contradicts, live
    conceded = _event(context, "GC", "tracked_goal", period=2, time_sec=745.5)  # dead time

    result = _repairer(context).repair(
        [scored, conceded], FIRST_HALF_LEFT, is_live=lambda event: event is scored
    )

    # The live twin survives and is relabelled to the polarity the orientation implies.
    assert scored in result.events
    assert _code(scored) == "GC"
    assert [r.reason for r in result.repairs] == [RELABEL_REASON]


def test_twin_resolution_between_two_live_twins_is_unchanged(context: AnalysisContext) -> None:
    conceded = _event(context, "GC", "tracked_goal", period=2, time_sec=745.0)
    scored = _event(context, "G", "left_goal", period=2, time_sec=745.0)

    result = _repairer(context).repair([conceded, scored], FIRST_HALF_LEFT, is_live=lambda _e: True)

    assert result.events == [conceded]


def test_apply_orientation_checks_twin_liveness_against_the_stoppages(
    context: AnalysisContext,
) -> None:
    scored = _event(context, "G", "left_goal", period=1, time_sec=100.0)
    conceded = _event(context, "GC", "tracked_goal", period=1, time_sec=101.0)
    stoppage = [
        Pass1AnchorCandidate(99.5, 1, TimeAnchorType.STOPPAGE_START, 0.9, verified=True),
        Pass1AnchorCandidate(130.0, 1, TimeAnchorType.STOPPAGE_END, 0.9, verified=True),
    ]
    conceded.definition = replace(conceded.definition, score=0)  # 1.5 s grace: dead at 101.0

    finalization = apply_orientation(
        [scored, conceded],
        FIRST_HALF_LEFT,
        context.profile,
        context.event_catalog,
        periods_count=4,
        anchors=[stoppage[0], stoppage[1]],
    )

    assert scored in finalization.events


def test_dead_time_probe_has_no_side_effects(context: AnalysisContext) -> None:
    event = _event(context, "ST", "center", time_sec=200.0)
    trailing = [Pass1AnchorCandidate(150.0, 1, TimeAnchorType.STOPPAGE_START, 0.9)]

    assert is_dead_time_event(event, trailing) is False
    assert event.review_reasons == []
