"""Post-verification near-duplicate suppression (#203)."""

from __future__ import annotations

from dataclasses import replace
from itertools import permutations
from pathlib import Path

import pytest

from tests.support import make_candidate, make_context
from tests.test_goal_stoppage import _job, _resolution, _ScriptedVerifier, _settings
from video_analyzer.pass1.deduplicator import DeduplicationResult
from video_analyzer.pass1.models import LabelConflictGroup, Pass1EventCandidate
from video_analyzer.pipeline.verification_stage import VerificationStage
from video_analyzer.sport import DefaultProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.duplicate_suppression import (
    DUPLICATE_SUPPRESSED,
    goal_side_key,
    suppress_duplicates,
)
from video_analyzer.verifier.goal_backtrack import GoalBacktrackResponse
from video_analyzer.verifier.models import GOAL_CAUSE_BACKTRACKED_REASON, UNVERIFIED_REASON

PROFILE = WaterPoloProfile()
CONTEXT = make_context()


def _event(
    name: str,
    time_sec: float,
    *,
    positive: bool = True,
    zone: str | None = None,
    confidence: float = 0.9,
    defended: str | None = "left",
) -> Pass1EventCandidate:
    event = make_candidate(
        CONTEXT, name, is_positive=positive, time_sec=time_sec, pool_zone_hint=zone
    )
    event.confidence = confidence
    event.orientation_defended_side = defended  # type: ignore[assignment]
    event.orientation_period_number = 1 if defended else None
    return event


def _kept(events: list[Pass1EventCandidate], groups=()) -> list[Pass1EventCandidate]:
    return suppress_duplicates(events, list(groups), PROFILE).events


# ------------------------------------------------------------------ Save / Steal guard


def test_save_then_steal_one_second_later_in_the_same_chunk_are_both_kept() -> None:
    save = _event("Save", 100.0, zone="left_goal")
    steal = _event("Steal", 101.0, zone="left_goal")

    assert _kept([save, steal]) == [save, steal]


def test_save_and_steal_of_one_conflict_group_within_a_quarter_second_collapse() -> None:
    save = _event("Save", 100.0, confidence=0.9)
    steal = _event("Steal", 100.25, confidence=0.8)
    group = LabelConflictGroup(candidates=[save, steal])

    result = suppress_duplicates([save, steal], [group], PROFILE)

    assert result.events == [save]
    assert result.removed == [steal]


def test_save_and_steal_of_one_conflict_group_one_second_apart_are_both_kept() -> None:
    save, steal = _event("Save", 100.0), _event("Steal", 101.0)
    group = LabelConflictGroup(candidates=[save, steal])

    assert _kept([save, steal], [group]) == [save, steal]


def test_save_and_steal_in_different_conflict_groups_are_both_kept() -> None:
    save, steal = _event("Save", 100.0), _event("Steal", 100.25)
    groups = [
        LabelConflictGroup(candidates=[save, _event("Turnover", 99.0, positive=False)]),
        LabelConflictGroup(candidates=[steal, _event("Key Pass", 101.0)]),
    ]

    assert _kept([save, steal], groups) == [save, steal]


# ------------------------------------------------------------------ shot pair and other pairs


def test_shot_on_goal_then_missed_shot_one_point_two_seconds_later_collapse() -> None:
    shot = _event("Shot on Goal", 641.0, zone="right_goal", confidence=0.9)
    missed = _event("Missed Shot", 642.2, positive=False, zone="opponent_goal_area", confidence=0.8)

    result = suppress_duplicates([shot, missed], [], PROFILE)

    assert result.events == [shot]
    assert result.suppressed[0].kept is shot


def test_shot_pair_keeps_the_higher_confidence_even_when_it_is_later() -> None:
    missed = _event("Missed Shot", 641.0, positive=False, confidence=0.8)
    shot = _event("Shot on Goal", 642.5, confidence=0.9)

    assert _kept([missed, shot]) == [shot]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("Assist", True), ("Goal", True)),
        (("Exclusion", False), ("Save", True)),
        (("Steal", True), ("Turnover", False)),
    ],
)
def test_unlisted_definition_pairs_are_never_merged(
    first: tuple[str, bool], second: tuple[str, bool]
) -> None:
    events = [
        _event(first[0], 100.0, positive=first[1]),
        _event(second[0], 100.0, positive=second[1]),
    ]

    assert _kept(events) == events


# ------------------------------------------------------------------ same definition and zones


def test_same_definition_on_opposite_absolute_sides_is_kept() -> None:
    first = _event("Save", 100.0, zone="left_goal")
    second = _event("Save", 101.0, zone="right_goal_area")

    assert _kept([first, second]) == [first, second]


@pytest.mark.parametrize(
    ("relative", "absolute", "defended"),
    [
        ("opponent_goal_area", "right_goal_area", "left"),
        ("tracked_goal_area", "left_goal", "left"),
        ("opponent_goal_area", "left_goal_area", "right"),
    ],
)
def test_same_definition_relative_and_absolute_zone_on_the_same_side_merge(
    relative: str, absolute: str, defended: str
) -> None:
    first = _event("Missed Shot", 210.0, positive=False, zone=relative, defended=defended)
    second = _event("Missed Shot", 211.0, positive=False, zone=absolute, defended=defended)

    assert len(_kept([first, second])) == 1


def test_relative_zone_resolving_to_the_other_side_is_kept() -> None:
    first = _event("Goal", 745.0, positive=False, zone="tracked_goal_area", defended="left")
    second = _event("Goal", 745.5, positive=False, zone="right_goal", defended="left")

    assert _kept([first, second]) == [first, second]


def test_unresolved_relative_zone_never_merges_with_an_absolute_one() -> None:
    first = _event("Save", 100.0, zone="tracked_goal_area", defended=None)
    second = _event("Save", 100.5, zone="left_goal", defended=None)

    assert _kept([first, second]) == [first, second]


def test_unresolved_relative_zones_merge_when_they_are_the_same_goal() -> None:
    first = _event("Save", 100.0, zone="tracked_goal_area", defended=None)
    second = _event("Save", 100.5, zone="tracked_goal", defended=None)

    assert len(_kept([first, second])) == 1


def test_reported_goal_side_wins_over_a_relative_zone() -> None:
    event = _event("Save", 100.0, zone="tracked_goal_area", defended="left")
    event.goal_side = "right"

    assert goal_side_key(event) == "right"


def test_same_definition_merges_within_one_chunk_when_zones_say_nothing() -> None:
    first = _event("Turnover", 300.0, positive=False, zone="center")
    second = _event("Turnover", 301.0, positive=False, zone=None)

    assert len(_kept([first, second])) == 1


@pytest.mark.parametrize(("gap", "merged"), [(1.5, True), (1.6, False)])
def test_same_definition_window_bound_is_inclusive(gap: float, merged: bool) -> None:
    first, second = _event("Save", 100.0), _event("Save", 100.0 + gap)

    assert (len(_kept([first, second])) == 1) is merged


# ------------------------------------------------------------------ winner and diagnostics


def test_equal_confidence_keeps_the_earlier_event() -> None:
    later = _event("Save", 1587.5, zone="right_goal", defended="right")
    earlier = _event("Save", 1586.5, zone="right_goal", defended="right")

    assert _kept([later, earlier]) == [earlier]


def test_higher_confidence_wins_over_the_earlier_time() -> None:
    earlier = _event("Missed Shot", 210.0, positive=False, confidence=0.85)
    later = _event("Missed Shot", 211.0, positive=False, confidence=0.9)

    assert _kept([earlier, later]) == [later]


def test_every_suppression_is_logged_with_the_kept_event_id() -> None:
    kept = _event("Goal", 745.0, positive=False, zone="tracked_goal_area")
    removed = _event("Goal", 745.5, positive=False, zone="left_goal")

    warnings = suppress_duplicates([kept, removed], [], PROFILE).warnings

    assert len(warnings) == 1
    label = removed.definition.short_name
    assert warnings[0].startswith(f"{DUPLICATE_SUPPRESSED}: removed '{label}' at 745.5s")
    assert f"id {kept.event_id}" in warnings[0]


def test_a_chain_of_three_detections_collapses_to_one_event() -> None:
    events = [
        _event("Save", 100.0, confidence=0.8),
        _event("Save", 101.0, confidence=0.95),
        _event("Save", 102.0, confidence=0.85),
    ]

    assert _kept(events) == [events[1]]


def test_the_closest_pair_settles_first_and_a_removed_event_is_never_compared_again() -> None:
    first = _event("Save", 100.0, confidence=0.9)
    removed_first = _event("Save", 100.5, confidence=0.8)
    best = _event("Save", 101.2, confidence=0.95)

    result = suppress_duplicates([first, removed_first, best], [], PROFILE)

    assert result.events == [best]
    assert [(item.removed, item.kept) for item in result.suppressed] == [
        (first, best),
        (removed_first, best),
    ]
    assert all(f"id {best.event_id}" in warning for warning in result.warnings)


def test_events_known_to_be_separate_are_never_merged() -> None:
    first, again, other = (_event("Steal", time_sec) for time_sec in (100.0, 100.25, 100.75))

    def are_separate(one: Pass1EventCandidate, two: Pass1EventCandidate) -> bool:
        return (one is other) != (two is other)

    result = suppress_duplicates([first, again, other], [], PROFILE, are_separate)

    assert result.events == [first, other]
    assert result.removed == [again]


@pytest.mark.parametrize(
    ("reports", "separate", "kept"),
    [
        # The best report lies between two actions and could be either of them.
        ([(99.5, 0.8), (100.1, 0.95), (100.5, 0.85)], {0, 2}, [0, 1]),
        # Both groups have absorbed a report before they are compared.
        ([(100.0, 0.7), (100.1, 0.8), (100.5, 0.95), (100.6, 0.9)], {0, 3}, [1, 2]),
    ],
)
def test_a_chain_never_joins_events_known_to_be_separate(
    reports: list[tuple[float, float]], separate: set[int], kept: list[int]
) -> None:
    events = [_event("Steal", time_sec, confidence=confidence) for time_sec, confidence in reports]

    def are_separate(one: Pass1EventCandidate, two: Pass1EventCandidate) -> bool:
        return {events.index(one), events.index(two)} == separate

    result = suppress_duplicates(events, [], PROFILE, are_separate)

    assert result.events == [events[index] for index in kept]


def test_a_chain_never_joins_events_at_opposite_goals() -> None:
    left = _event("Save", 100.0, zone="left_goal", confidence=0.5)
    unknown = _event("Save", 100.25, zone=None, confidence=0.75)
    right = _event("Save", 100.75, zone="right_goal", confidence=1.0)

    result = suppress_duplicates([left, unknown, right], [], PROFILE)

    assert result.events == [unknown, right]
    assert [(item.removed, item.kept) for item in result.suppressed] == [(left, unknown)]


def test_a_chain_never_merges_an_absorbed_save_into_a_steal_outside_its_conflict_group() -> None:
    save = _event("Save", 100.0, confidence=0.9)
    other_save = _event("Save", 100.125, confidence=0.8)
    steal = _event("Steal", 100.5, confidence=1.0)
    group = LabelConflictGroup(candidates=[save, steal])

    result = suppress_duplicates([save, other_save, steal], [group], PROFILE)

    assert result.events == [save, steal]
    assert [(item.removed, item.kept) for item in result.suppressed] == [(other_save, save)]


def test_a_chain_merges_only_members_within_the_window_of_the_survivor() -> None:
    first = _event("Save", 100.0, confidence=0.8)
    middle = _event("Save", 101.0, confidence=0.9)
    last = _event("Save", 102.4, confidence=0.95)

    result = suppress_duplicates([first, middle, last], [], PROFILE)

    assert result.events == [middle, last]
    assert [(item.removed, item.kept) for item in result.suppressed] == [(first, middle)]


def test_kept_events_stay_in_input_order_and_the_input_is_not_modified() -> None:
    events = [_event("Save", 105.0), _event("Steal", 50.0), _event("Save", 104.0)]
    original = list(events)

    assert _kept(events) == [events[1], events[2]]
    assert events == original


@pytest.mark.parametrize("reason", [UNVERIFIED_REASON, GOAL_CAUSE_BACKTRACKED_REASON])
def test_unverified_and_backtracked_events_are_never_touched(reason: str) -> None:
    first, second = _event("Save", 100.0), _event("Save", 100.5)
    second.review_reasons.append(reason)

    assert _kept([first, second]) == [first, second]


def test_neutral_profile_disables_the_suppression() -> None:
    events = [_event("Save", 100.0), _event("Save", 100.5)]

    assert suppress_duplicates(events, [], DefaultProfile()).events == events


def test_water_polo_rules_are_keyed_by_system_definition_ids() -> None:
    rules = PROFILE.duplicate_suppression_rules
    assert rules is not None

    assert rules.window_sec(wp.SAVE, wp.SAVE, same_conflict_group=False) == 1.5
    shots = (wp.SHOT_ON_GOAL, wp.MISSED_SHOT, wp.SHOT_BLOCKED, wp.PENALTY_MISSED)
    for first, second in permutations(shots, 2):
        assert rules.window_sec(first, second, same_conflict_group=False) == 1.5
    assert rules.window_sec(wp.SHOT_BLOCKED, wp.FIELD_BLOCK, same_conflict_group=True) is None
    assert rules.window_sec(wp.SHOT_BLOCKED, wp.GOAL, same_conflict_group=True) is None
    # The foul and the shot of one penalty are two events of different players.
    for other in (wp.PENALTY_EARNED, wp.PENALTY_COMMITTED, wp.GOAL):
        assert rules.window_sec(wp.PENALTY_MISSED, other, same_conflict_group=True) is None
    assert rules.window_sec(wp.STEAL, wp.SAVE, same_conflict_group=False) is None
    assert rules.window_sec(wp.STEAL, wp.SAVE, same_conflict_group=True) == 0.5
    assert rules.window_sec(wp.ASSIST, wp.GOAL, same_conflict_group=True) is None
    assert rules.longest_window_sec == 1.5


@pytest.mark.parametrize(("other", "positive"), [("Shot on Goal", True), ("Missed Shot", False)])
def test_a_blocked_shot_re_detected_as_another_shot_outcome_collapses(
    other: str, positive: bool
) -> None:
    blocked = _event("Shot Blocked", 100.0, positive=False, zone="right_goal", confidence=0.9)
    duplicate = _event(other, 101.0, positive=positive, zone="right_goal", confidence=0.7)

    assert _kept([blocked, duplicate]) == [blocked]


def test_a_missed_penalty_re_detected_as_a_shot_on_goal_collapses() -> None:
    penalty = _event("Penalty Missed", 100.0, positive=False, zone="right_goal", confidence=0.9)
    shot = _event("Shot on Goal", 101.0, zone="right_goal", confidence=0.7)

    assert _kept([penalty, shot]) == [penalty]


def test_one_shot_detected_with_all_three_outcomes_keeps_only_the_best() -> None:
    shot = _event("Shot on Goal", 100.0, confidence=0.7)
    blocked = _event("Shot Blocked", 100.5, positive=False, confidence=0.9)
    missed = _event("Missed Shot", 101.0, positive=False, confidence=0.8)

    result = suppress_duplicates([shot, blocked, missed], [], PROFILE)

    assert result.events == [blocked]
    assert [item.kept for item in result.suppressed] == [blocked, blocked]


# ------------------------------------------------------------------ verification stage


class _BacktrackRecorder(_ScriptedVerifier):
    def __init__(self) -> None:
        super().__init__()
        self.goal_times: list[float] = []

    def backtrack_goals(self, context, requests, mezzanine_path, work_dir, cancel_event=None):
        self.goal_times = [request.goal_time_sec for request in requests]
        return GoalBacktrackResponse()


def test_stage_suppresses_a_re_detected_goal_before_back_tracking(tmp_path: Path) -> None:
    first = _event("Goal", 745.0, positive=False, zone="tracked_goal_area", defended=None)
    second = _event("Goal", 745.5, positive=False, zone="left_goal", defended=None)
    verifier = _BacktrackRecorder()

    result = VerificationStage(verifier, _settings()).run(
        _job([first, second], [], tmp_path), _resolution()
    )

    assert result.events == [first]
    assert verifier.goal_times == [745.0]
    assert any(w.startswith(DUPLICATE_SUPPRESSED) for w in result.warnings)
    record = next(r for r in result.verdicts if r.subject_object_id == id(second))
    assert record.survived is False


def test_stage_uses_the_dedup_conflict_groups_for_the_save_steal_guard(tmp_path: Path) -> None:
    save, steal = _event("Save", 100.0), _event("Steal", 100.25, confidence=0.8)
    grouped = DeduplicationResult(
        candidates=[save, steal],
        raw_count=2,
        warnings=[],
        conflict_groups=[LabelConflictGroup(candidates=[save, steal])],
    )
    job = replace(_job([save, steal], [], tmp_path), dedup=grouped)

    result = VerificationStage(_ScriptedVerifier(), _settings()).run(job, _resolution())

    assert [event.video_time_sec for event in result.events] == [100.0]
