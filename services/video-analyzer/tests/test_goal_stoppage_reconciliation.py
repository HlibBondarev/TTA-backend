"""Post-refinement goal-stoppage check and chronological draft events (#233, #236)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from tests.support import (
    CODE_GOAL,
    CODE_GOAL_CONCEDED,
    CODE_KEY_PASS,
    CODE_STEAL,
    make_candidate,
    make_context,
)
from tests.test_orchestrator_and_api import MockFFmpegClient, _orchestrator_with
from video_analyzer.debug import load_replay_bundle
from video_analyzer.media.ffmpeg_client import FFmpegClient, VideoChunk
from video_analyzer.pass1.gemini_client import BasePass1Analyzer
from video_analyzer.pass1.models import (
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
    Pass1RawAnchor,
    Pass1RawEvent,
)
from video_analyzer.pass1.stoppage_plausibility import STOPPAGE_TOO_SHORT
from video_analyzer.pipeline.anchor_refinement import refine_segmented_anchors
from video_analyzer.schemas.draft import TimeAnchorType, VideoAnalysisDraft
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport import DefaultProfile
from video_analyzer.sport.profile import (
    GoalStoppageRules,
    StoppageReason,
    WaterPoloProfile,
)
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.goal_backtrack import GoalBacktrackResponse
from video_analyzer.verifier.goal_stoppage import (
    PostRefinementGoalCheck,
    reconcile_post_refinement_goals,
)
from video_analyzer.verifier.models import (
    GOAL_WITHOUT_STOPPAGE_REASON,
    REJECTED_GOAL_STOPPAGE_DROPPED,
    SHORT_GOAL_STOPPAGE_REASON,
    GoalCauseVerdict,
    VerificationResult,
)

PROFILE = WaterPoloProfile()
START = TimeAnchorType.STOPPAGE_START
END = TimeAnchorType.STOPPAGE_END
PERIOD_START = TimeAnchorType.PERIOD_START
PERIOD_END = TimeAnchorType.PERIOD_END
GOAL_SEC = 100.0
WHISTLE_SEC = 101.0


def _goal(
    time_sec: float = GOAL_SEC, *, conceded: bool = True, period: int = 1
) -> Pass1EventCandidate:
    goal = make_candidate(make_context(), "Goal", is_positive=not conceded, time_sec=time_sec)
    goal.period_number = period
    return goal


def _anchor(
    kind: TimeAnchorType,
    time_sec: float,
    reason: StoppageReason | None = None,
    period: int = 1,
) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        time_sec, period, kind, confidence=0.95, verified=True, stoppage_reason=reason
    )


def _pair(
    duration_sec: float,
    start_sec: float = WHISTLE_SEC,
    reason: StoppageReason | None = StoppageReason.GOAL,
    period: int = 1,
) -> list[Pass1AnchorCandidate]:
    return [
        _anchor(START, start_sec, reason, period),
        _anchor(END, start_sec + duration_sec, period=period),
    ]


def _unverified(pair: Sequence[Pass1AnchorCandidate]) -> list[Pass1AnchorCandidate]:
    """The same stoppage with a verified start and an end the verifier did not confirm."""
    start, end = pair
    return [start, replace(end, verified=False)]


def _reconcile(
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    dropped: Sequence[Pass1AnchorCandidate] = (),
) -> PostRefinementGoalCheck:
    return reconcile_post_refinement_goals(events, anchors, dropped, PROFILE)


def _assert_untouched(check: PostRefinementGoalCheck, goal: Pass1EventCandidate) -> None:
    assert check.events == [goal]
    assert check.decisions == []
    assert check.warnings == []
    assert goal.needs_review is False
    assert goal.review_reasons == []


# ------------------------------------------------------------------ stoppage dropped as too short


def test_goal_whose_only_stoppage_was_too_short_is_dropped() -> None:
    # v5: the false goal at 1118.0 s kept its place after its 6 s stoppage was removed (#233).
    goal = _goal(1118.0)
    refinement = refine_segmented_anchors(_pair(6.0, start_sec=1119.0), [goal], PROFILE)

    check = _reconcile([goal], refinement.anchors, refinement.plausibility.dropped)

    assert refinement.anchors == []
    assert check.events == []
    assert check.dropped == [goal]
    assert check.decisions[0].reason == STOPPAGE_TOO_SHORT
    assert check.warnings[0].startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal 'GC' at")
    assert STOPPAGE_TOO_SHORT in check.warnings[0]


def test_goal_with_another_valid_stoppage_survives_an_unrelated_too_short_one() -> None:
    goal = _goal()

    check = _reconcile([goal], _pair(20.0, start_sec=102.0), _pair(5.0, start_sec=99.5))

    _assert_untouched(check, goal)


def test_dropped_stoppage_that_ended_before_the_goal_never_drops_it() -> None:
    goal = _goal()
    earlier = [_anchor(START, 99.0), _anchor(END, 99.9)]

    check = _reconcile([goal], _pair(20.0, start_sec=300.0), earlier)

    assert check.events == [goal]
    assert goal.review_reasons == [GOAL_WITHOUT_STOPPAGE_REASON]


def test_dropped_stoppage_of_another_period_never_drops_the_goal() -> None:
    goal = _goal(period=2)

    check = _reconcile([goal], [], _pair(5.0, period=1))

    assert check.events == [goal]


# ------------------------------------------------------------------ buzzer-beater


@pytest.mark.parametrize("dropped", [[], _pair(5.0)], ids=["no-stoppage", "short-stoppage-dropped"])
@pytest.mark.parametrize("period_end_sec", [99.0, 100.0, 105.0])
def test_buzzer_beater_survives_on_the_period_end(
    period_end_sec: float, dropped: list[Pass1AnchorCandidate]
) -> None:
    goal = _goal()
    # An unrelated stoppage earlier in the match, so an unbacked goal would be flagged.
    anchors = [*_pair(20.0, start_sec=40.0), _anchor(PERIOD_END, period_end_sec)]

    check = _reconcile([goal], anchors, dropped)

    _assert_untouched(check, goal)


@pytest.mark.parametrize(
    ("period_end_sec", "period"), [(98.999, 1), (105.001, 1), (102.0, 2)], ids=str
)
def test_period_end_outside_the_window_or_period_does_not_back_the_goal(
    period_end_sec: float, period: int
) -> None:
    goal = _goal()

    check = _reconcile([goal], [_anchor(PERIOD_END, period_end_sec, period=period)], _pair(5.0))

    assert check.dropped == [goal]


def test_buzzer_beater_with_a_short_surviving_stoppage_keeps_goal_and_stoppage() -> None:
    goal = _goal()
    anchors = [*_pair(8.0), _anchor(PERIOD_END, 103.0)]

    check = _reconcile([goal], anchors)

    _assert_untouched(check, goal)
    assert check.anchors == anchors


# ------------------------------------------------------------------ surviving stoppage duration


@pytest.mark.parametrize(
    ("duration_sec", "outcome"),
    [
        (7.0, "dropped"),
        (9.0, "dropped"),
        (10.999, "dropped"),
        (11.0, "flagged"),
        (14.0, "flagged"),
        (14.999, "flagged"),
        (15.0, "kept"),
        (48.5, "kept"),
    ],
)
def test_stoppage_duration_decides_between_drop_review_and_keep(
    duration_sec: float, outcome: str
) -> None:
    goal = _goal()
    pair = _pair(duration_sec)

    check = _reconcile([goal], pair)

    if outcome == "kept":
        _assert_untouched(check, goal)
        assert check.anchors == pair
        return
    assert check.decisions[0].reason == SHORT_GOAL_STOPPAGE_REASON
    assert check.decisions[0].dropped is (outcome == "dropped")
    assert (goal in check.events) is (outcome == "flagged")


def test_goal_with_a_suspect_stoppage_is_kept_and_flagged_once() -> None:
    # v5: the real goal at 1988.5 s has a 14 s stoppage, so this range must never drop a goal.
    goal = _goal(1988.5)
    pair = _pair(14.0, start_sec=1990.0)

    first = _reconcile([goal], pair)
    second = _reconcile(first.events, first.anchors)

    assert second.events == first.events == [goal]
    assert second.anchors == first.anchors == pair
    assert goal.needs_review is True
    assert goal.review_reasons == [SHORT_GOAL_STOPPAGE_REASON]
    assert first.flagged == [goal]
    assert first.warnings[0].startswith(f"{SHORT_GOAL_STOPPAGE_REASON}: flagged for review goal")
    assert "14.0s" in first.warnings[0]


def test_open_trailing_stoppage_backs_the_goal() -> None:
    goal = _goal()

    check = _reconcile([goal], [_anchor(START, WHISTLE_SEC, StoppageReason.GOAL)])

    _assert_untouched(check, goal)


def test_the_longest_of_several_stoppages_decides() -> None:
    goal = _goal()
    anchors = [*_pair(1.5, start_sec=99.5), *_pair(20.0, start_sec=102.0)]

    check = _reconcile([goal], anchors)

    _assert_untouched(check, goal)
    assert check.anchors == anchors


@pytest.mark.parametrize(
    ("start_sec", "linked"), [(98.999, False), (99.0, True), (105.0, True), (105.001, False)]
)
def test_goal_window_bounds_are_inclusive(start_sec: float, linked: bool) -> None:
    goal = _goal()

    check = _reconcile([goal], _pair(9.0, start_sec=start_sec))

    assert (check.dropped == [goal]) is linked


# ------------------------------------------------------------------ unverified stoppage ends


def test_short_stoppage_with_an_unverified_end_only_flags_the_goal() -> None:
    # Pass 1 ended the stoppage of the real v5 goal at 1444.5 s after 8.5 s; only the verifier
    # moved that end to 1468.0 s, so an unverified end must never drop a goal.
    goal = _goal(1444.5)
    pair = _unverified(_pair(8.5, start_sec=1445.5))

    check = _reconcile([goal], pair)

    assert check.events == [goal]
    assert check.flagged == [goal]
    assert goal.needs_review is True
    assert goal.review_reasons == [SHORT_GOAL_STOPPAGE_REASON]
    assert check.anchors == pair
    assert check.removed_anchors == []
    assert len(check.warnings) == 1
    assert check.warnings[0].startswith(f"{SHORT_GOAL_STOPPAGE_REASON}: flagged for review goal")
    assert "not confirmed by the verifier" in check.warnings[0]


def test_too_short_stoppage_with_an_unverified_end_only_flags_the_goal() -> None:
    # The same for the real v5 goal at 1382.8 s, whose Pass 1 stoppage lasted 6 s.
    goal = _goal(1382.8)
    refinement = refine_segmented_anchors(
        _unverified(_pair(6.0, start_sec=1384.0)), [goal], PROFILE
    )

    check = _reconcile([goal], refinement.anchors, refinement.plausibility.dropped)

    assert refinement.anchors == []
    assert check.events == [goal]
    assert goal.needs_review is True
    assert goal.review_reasons == [GOAL_WITHOUT_STOPPAGE_REASON]
    assert check.decisions[0].reason == GOAL_WITHOUT_STOPPAGE_REASON
    assert check.warnings[0].startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: flagged for review goal")
    assert STOPPAGE_TOO_SHORT in check.warnings[0]


@pytest.mark.parametrize("refined_away", [False, True], ids=["surviving", "refined-away"])
def test_only_the_end_has_to_be_verified(refined_away: bool) -> None:
    goal = _goal()
    start, end = _pair(9.0)
    pair = [replace(start, verified=False), end]

    check = _reconcile([goal], [], pair) if refined_away else _reconcile([goal], pair)

    assert check.dropped == [goal]


@pytest.mark.parametrize("verified", [True, False])
def test_a_dropped_stoppage_without_an_end_is_judged_by_its_start(verified: bool) -> None:
    goal = _goal()
    start = replace(_anchor(START, WHISTLE_SEC), verified=verified)

    check = _reconcile([goal], [], [start])

    assert (goal in check.dropped) is verified
    assert (goal in check.flagged) is not verified


@pytest.mark.parametrize("refined_away", [False, True], ids=["surviving", "refined-away"])
@pytest.mark.parametrize("unverified_index", [0, 1])
def test_one_unverified_end_among_several_stoppages_protects_the_goal(
    unverified_index: int, refined_away: bool
) -> None:
    goal = _goal()
    pairs = [_pair(2.0, start_sec=99.5), _pair(9.0, start_sec=102.0)]
    pairs[unverified_index] = _unverified(pairs[unverified_index])
    anchors = [anchor for pair in pairs for anchor in pair]

    check = _reconcile([goal], [], anchors) if refined_away else _reconcile([goal], anchors)

    assert check.flagged == [goal]
    assert check.removed_anchors == []


@pytest.mark.parametrize(
    ("surviving_confirmed", "refined_away_confirmed", "dropped"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_a_refined_away_stoppage_beside_a_short_one_must_be_confirmed_too(
    surviving_confirmed: bool, refined_away_confirmed: bool, dropped: bool
) -> None:
    goal = _goal()
    surviving = _pair(9.0, start_sec=104.0)
    refined_away = _pair(3.0, start_sec=100.5)
    if not surviving_confirmed:
        surviving = _unverified(surviving)
    if not refined_away_confirmed:
        refined_away = _unverified(refined_away)

    check = _reconcile([goal], surviving, refined_away)

    assert (goal in check.dropped) is dropped
    assert (goal in check.flagged) is not dropped
    assert check.decisions[0].reason == SHORT_GOAL_STOPPAGE_REASON
    assert check.removed_anchors == (surviving if dropped else [])


# ------------------------------------------------------------------ stoppage cascade


def test_goal_with_a_short_stoppage_takes_its_goal_stoppage_pair_with_it() -> None:
    # v5: the false goal at 99.5 s had a 9 s `goal` stoppage at 101.0-110.0 s (#236).
    goal, other = _goal(99.5), _goal(228.0)
    short, valid = _pair(9.0, start_sec=101.0), _pair(48.5, start_sec=230.0)

    check = _reconcile([goal, other], [*short, *valid])

    assert check.events == [other]
    assert check.anchors == valid
    assert check.removed_anchors == short
    goal_warning, *anchor_warnings = check.warnings
    assert goal_warning.startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal 'GC' at 99.5s")
    assert SHORT_GOAL_STOPPAGE_REASON in goal_warning
    assert "9.0s" in goal_warning
    assert len(anchor_warnings) == 2
    assert all(w.startswith(REJECTED_GOAL_STOPPAGE_DROPPED) for w in anchor_warnings)


@pytest.mark.parametrize("reason", [StoppageReason.TIMEOUT, StoppageReason.PENALTY, None], ids=str)
def test_short_stoppage_without_a_goal_reason_is_never_removed(
    reason: StoppageReason | None,
) -> None:
    goal = _goal()
    pair = _pair(9.0, reason=reason)

    check = _reconcile([goal], pair)

    assert check.dropped == [goal]
    assert check.anchors == pair
    assert check.removed_anchors == []


def test_short_stoppage_shared_with_a_surviving_goal_is_never_removed() -> None:
    dropped = _goal(100.0)
    # A buzzer-beater 4.5 s later survives on the period end and shares the stoppage start.
    surviving = _goal(104.5, conceded=False)
    pair = _pair(8.0, start_sec=104.0)
    anchors = [*pair, _anchor(PERIOD_END, 109.0)]

    check = _reconcile([dropped, surviving], anchors)

    assert check.dropped == [dropped]
    assert check.events == [surviving]
    assert check.anchors == anchors


def test_two_dropped_goals_remove_their_shared_stoppage_once() -> None:
    goals = [_goal(100.0), _goal(100.5, conceded=False)]
    pair = _pair(9.0)

    check = _reconcile(goals, pair)

    assert check.dropped == goals
    assert check.anchors == []
    assert check.removed_anchors == pair


# ------------------------------------------------------------------ goals without any stoppage


def test_goal_without_any_stoppage_is_kept_and_flagged() -> None:
    # v5: the nearest stoppage of the false goal at 2103.5 s is a timeout 6 s later.
    goal = _goal(2103.5)
    timeout = _pair(20.0, start_sec=2109.5, reason=StoppageReason.TIMEOUT)

    check = _reconcile([goal], timeout)

    assert check.events == [goal]
    assert check.anchors == timeout
    assert goal.needs_review is True
    assert goal.review_reasons == [GOAL_WITHOUT_STOPPAGE_REASON]
    assert check.warnings[0].startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: flagged for review goal")


def test_goal_without_a_stoppage_is_flagged_when_all_stoppages_were_refined_away() -> None:
    goal = _goal()

    check = _reconcile([goal], [], _pair(5.0, start_sec=300.0))

    assert check.flagged == [goal]


def test_match_without_any_stoppage_leaves_goals_untouched() -> None:
    goal = _goal()
    boundaries = [_anchor(PERIOD_START, 5.0), _anchor(PERIOD_END, 400.0)]

    check = _reconcile([goal], boundaries)

    _assert_untouched(check, goal)


def test_an_earlier_review_reason_is_not_repeated() -> None:
    goal = _goal()
    goal.review_reasons.append(GOAL_WITHOUT_STOPPAGE_REASON)

    _reconcile([goal], _pair(20.0, start_sec=300.0))

    assert goal.review_reasons == [GOAL_WITHOUT_STOPPAGE_REASON]


# ------------------------------------------------------------------ scope and profiles


def test_non_goal_events_are_never_touched() -> None:
    steal = make_candidate(make_context(), "Steal", time_sec=GOAL_SEC)
    pair = _pair(9.0)

    check = _reconcile([steal], pair, _pair(5.0))

    assert check.events == [steal]
    assert check.anchors == pair
    assert steal.review_reasons == []


def test_profile_without_goal_stoppage_rules_changes_nothing() -> None:
    goal, pair = _goal(), _pair(9.0)

    check = reconcile_post_refinement_goals([goal], pair, _pair(5.0), DefaultProfile())

    _assert_untouched(check, goal)
    assert check.anchors == pair


class _CustomRulesProfile(WaterPoloProfile):
    def __init__(self, min_sec: float, suspect_sec: float) -> None:
        self._rules = GoalStoppageRules(1.0, 5.0, 0.8, min_sec, suspect_sec)

    @property
    def goal_stoppage_rules(self) -> GoalStoppageRules | None:
        return self._rules


@pytest.mark.parametrize(
    ("min_sec", "suspect_sec", "outcome"),
    [(0.0, 0.0, "kept"), (11.0, 0.0, "dropped"), (8.0, 0.0, "kept"), (0.0, 15.0, "flagged")],
)
def test_zero_thresholds_disable_their_rule(
    min_sec: float, suspect_sec: float, outcome: str
) -> None:
    goal = _goal()

    check = reconcile_post_refinement_goals(
        [goal], _pair(9.0), [], _CustomRulesProfile(min_sec, suspect_sec)
    )

    assert (goal in check.dropped, goal in check.flagged) == (
        outcome == "dropped",
        outcome == "flagged",
    )


def test_duration_thresholds_default_to_disabled_and_are_set_for_water_polo() -> None:
    neutral = GoalStoppageRules(pre_sec=1.0, post_sec=5.0, drop_confidence=0.8)
    rules = PROFILE.goal_stoppage_rules

    assert (neutral.min_goal_stoppage_sec, neutral.suspect_goal_stoppage_sec) == (0.0, 0.0)
    assert rules is not None
    assert (rules.min_goal_stoppage_sec, rules.suspect_goal_stoppage_sec) == (11.0, 15.0)


# ------------------------------------------------------------------ pipeline


class _ScriptedPass1(BasePass1Analyzer):
    """Reports the scripted ``(time, code, period)`` events and stoppages in their chunk."""

    def __init__(
        self,
        events: Sequence[tuple[float, str, int]],
        stoppages: Sequence[tuple[float, float]] = (),
    ) -> None:
        self._events = events
        self._anchors = [
            (5.0, PERIOD_START, None),
            (220.0, PERIOD_END, None),
            *((start, START, StoppageReason.GOAL) for start, _ in stoppages),
            *((end, END, None) for _, end in stoppages),
        ]

    def analyze_chunk(self, context, chunk: VideoChunk) -> Pass1ChunkResult:
        def inside(time_sec: float) -> bool:
            return chunk.start_sec <= time_sec < chunk.end_sec

        return Pass1ChunkResult(
            time_anchors=[
                Pass1RawAnchor(
                    time_sec=time_sec - chunk.start_sec,
                    period_number=1,
                    type=kind,
                    confidence=0.95,
                    stoppage_reason=reason,
                )
                for time_sec, kind, reason in self._anchors
                if inside(time_sec)
            ],
            period_events=[
                Pass1RawEvent(
                    time_sec=time_sec - chunk.start_sec,
                    prompt_code=code,
                    period_number=period,
                    acting_team="opponent" if code == CODE_GOAL_CONCEDED else "tracked",
                    confidence=0.93,
                )
                for time_sec, code, period in self._events
                if inside(time_sec)
            ],
        )


class _TwoChunkFFmpeg(MockFFmpegClient):
    def create_pass1_chunks(self, video_path, probe, output_dir, **kwargs):
        output_dir.mkdir(parents=True, exist_ok=True)
        FFmpegClient.mezzanine_path(output_dir).write_bytes(b"mezzanine")
        return [
            VideoChunk(index=index, start_sec=start, end_sec=end, path=output_dir / f"{index}.mp4")
            for index, (start, end) in enumerate(((0.0, 100.0), (100.0, 240.0)))
        ]


class _ConfirmingVerifier(BaseEventVerifier):
    """Keeps every candidate and confirms every anchor at its time."""

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        for anchor in anchors:
            anchor.verified = True
        return VerificationResult(events=list(events), anchors=list(anchors))


class _FailingVerifier(BaseEventVerifier):
    """The verification stage fails open."""

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        raise RuntimeError("the verifier is unavailable")


class _BacktrackingVerifier(BaseEventVerifier):
    """Keeps every candidate and answers one cause per scored goal, 7 s into its clip."""

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        return VerificationResult(events=list(events), anchors=list(anchors))

    def backtrack_goals(self, context, requests, mezzanine_path, work_dir, cancel_event=None):
        return GoalBacktrackResponse(
            verdicts={
                request.item_id: GoalCauseVerdict(
                    item_id=request.item_id,
                    cause_prompt_code=CODE_KEY_PASS,
                    cause_offset_sec=7.0,
                    confidence=0.95,
                )
                for request in requests
                if request.goal.definition.is_positive
            }
        )


def _run(
    request: AnalyzeJobRequest,
    tmp_path: Path,
    pass1: BasePass1Analyzer,
    verifier: BaseEventVerifier | None = None,
) -> tuple[VideoAnalysisDraft, Path]:
    orchestrator = _orchestrator_with(tmp_path, pass1=pass1, ffmpeg=_TwoChunkFFmpeg())
    orchestrator._verifier = verifier
    debug_dir = tmp_path / "debug"
    return orchestrator.run(request, debug_dir=debug_dir), debug_dir


def test_pipeline_drops_goals_with_too_short_stoppages_before_linking_and_pass2(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    pass1 = _ScriptedPass1(
        events=[
            (36.0, CODE_STEAL, 1),
            (40.0, CODE_GOAL, 1),  # 6 s stoppage: removed by the refinement (#233)
            (80.0, CODE_GOAL_CONCEDED, 1),  # 9 s stoppage: under the goal minimum (#236)
            (85.0, CODE_STEAL, 1),  # dead time only while the 9 s stoppage exists
            (120.0, CODE_GOAL, 1),  # 14 s stoppage: review
            (160.0, CODE_GOAL_CONCEDED, 1),  # 20 s stoppage: valid
        ],
        stoppages=[(41.0, 47.0), (81.0, 90.0), (121.0, 135.0), (161.0, 181.0)],
    )

    draft, debug_dir = _run(sample_job_request, tmp_path, pass1, _ConfirmingVerifier())

    assert [event.video_time_sec for event in draft.events] == [36.0, 85.0, 120.0, 160.0]
    assert draft.events[0].is_lead_to_goal is False  # its goal is gone
    assert SHORT_GOAL_STOPPAGE_REASON in draft.events[2].review_reasons
    assert draft.events[2].needs_review is True
    assert SHORT_GOAL_STOPPAGE_REASON not in draft.events[3].review_reasons
    stoppages = [
        a.video_time_sec
        for a in draft.time_anchors
        if a.type in (TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END)
    ]
    assert stoppages == [121.0, 135.0, 161.0, 181.0]
    dropped = [
        warning
        for warning in draft.diagnostics.warnings
        if warning.startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal")
    ]
    assert len(dropped) == 2
    links = load_replay_bundle(debug_dir).goal_links
    assert links is not None
    assert [link.goal_video_time_sec for link in links.links] == [120.0, 160.0]


@pytest.mark.parametrize("verifier", [None, _FailingVerifier()], ids=["disabled", "failed-open"])
def test_pipeline_never_drops_goals_on_unverified_stoppages(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path, verifier: BaseEventVerifier | None
) -> None:
    pass1 = _ScriptedPass1(
        events=[(40.0, CODE_GOAL, 1), (80.0, CODE_GOAL_CONCEDED, 1)],
        stoppages=[(41.0, 47.0), (81.0, 90.0)],
    )

    draft, _ = _run(sample_job_request, tmp_path, pass1, verifier)

    assert [event.video_time_sec for event in draft.events] == [40.0, 80.0]
    too_short, short = draft.events
    assert too_short.needs_review is True
    assert GOAL_WITHOUT_STOPPAGE_REASON in too_short.review_reasons
    assert short.needs_review is True
    assert SHORT_GOAL_STOPPAGE_REASON in short.review_reasons
    assert [anchor.video_time_sec for anchor in draft.time_anchors][1:3] == [81.0, 90.0]


def test_dropped_goals_and_stoppages_are_traceable_in_the_stage_artifact(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    pass1 = _ScriptedPass1(events=[(80.0, CODE_GOAL_CONCEDED, 1)], stoppages=[(81.0, 90.0)])

    _, debug_dir = _run(sample_job_request, tmp_path, pass1, _ConfirmingVerifier())

    stages = load_replay_bundle(debug_dir).stages
    assert stages is not None
    by_name = {stage.name: stage for stage in stages.stages}
    events, anchors = by_name["goal_stoppage_events"], by_name["goal_stoppage_anchors"]
    assert (events.input_count, events.output_count) == (1, 0)
    assert (anchors.input_count, anchors.output_count) == (4, 2)
    assert by_name["anchor_refinement"].output_ids == anchors.input_ids
    assert by_name["dead_time_filter"].input_ids == events.output_ids


# Pass 1 labelled the first events with a later period, as v5 did: the deduplicator then puts
# them after the later events, and the period segmentation relabels without re-sorting.
_MISLABELLED_EVENTS = [
    (40.0, CODE_STEAL, 3),
    (45.0, CODE_GOAL, 3),
    (110.0, CODE_GOAL_CONCEDED, 1),
    (150.0, CODE_STEAL, 2),
    (155.0, CODE_GOAL, 2),
]


@pytest.mark.parametrize(
    ("verifier", "expected_sec", "cause_sec"),
    [
        (None, [40.0, 45.0, 110.0, 150.0, 155.0], {40.0, 150.0}),
        # A cause is created 3 s before each scored goal (offset 7 s in a clip from goal - 10 s).
        (
            _BacktrackingVerifier(),
            [40.0, 42.0, 45.0, 110.0, 150.0, 152.0, 155.0],
            {42.0, 152.0},
        ),
    ],
    ids=["relabelled", "back-tracked"],
)
def test_draft_events_links_and_pass2_indices_are_chronological(
    sample_job_request: AnalyzeJobRequest,
    tmp_path: Path,
    verifier: BaseEventVerifier | None,
    expected_sec: list[float],
    cause_sec: set[float],
) -> None:
    draft, debug_dir = _run(
        sample_job_request, tmp_path, _ScriptedPass1(_MISLABELLED_EVENTS), verifier
    )

    assert [event.video_time_sec for event in draft.events] == expected_sec
    # The linker's 0-based indices point into the same order as the draft.
    assert {e.video_time_sec for e in draft.events if e.is_lead_to_goal} == cause_sec
    # event_001..event_NNN follow the draft order.
    recorded = [
        json.loads(path.read_text(encoding="utf-8"))["videoTimeSec"]
        for path in sorted(debug_dir.glob("event_*_pass2.json"))
    ]
    assert recorded == expected_sec
    anchor_sec = [anchor.video_time_sec for anchor in draft.time_anchors]
    assert anchor_sec == sorted(anchor_sec)
