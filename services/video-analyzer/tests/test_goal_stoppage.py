"""Goal-stoppage cross-check and the two-phase verification stage (#181)."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from tests.support import make_candidate, make_context
from tests.test_verifier import _anchor, _verdict, _verifier
from video_analyzer.config import Settings
from video_analyzer.pass1.deduplicator import DeduplicationResult
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.period_segmenter import PeriodRules
from video_analyzer.pipeline.budget_scaling import scale_job_limits
from video_analyzer.pipeline.orientation import MatchOrientation, resolve_match_orientation
from video_analyzer.pipeline.orientation_stage import OrientationResolution
from video_analyzer.pipeline.verification_stage import (
    VerificationJob,
    VerificationStage,
    merge_phases,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import DefaultProfile
from video_analyzer.sport.profile import WaterPoloProfile
from video_analyzer.verifier.base import BaseEventVerifier
from video_analyzer.verifier.goal_stoppage import (
    StoppageJudgement,
    cross_check_goal_stoppages,
    judgements_from_records,
)
from video_analyzer.verifier.models import (
    GOAL_WITHOUT_STOPPAGE_REASON,
    UNVERIFIED_REASON,
    VerdictKind,
    VerdictRecord,
    VerdictStatus,
    VerificationResult,
)

PROFILE = WaterPoloProfile()
START = TimeAnchorType.STOPPAGE_START
END = TimeAnchorType.STOPPAGE_END
RULES = PeriodRules(
    periods_count=4,
    nominal_period_sec=480.0,
    period_start_lead_sec=15.0,
    breaks_sec=(120.0, 180.0, 120.0, 120.0),
)
DURATION_SEC = 2417.0
FIRST_HALF_LEFT = resolve_match_orientation(ends_swap_after_period=2, hint="left")


def _goal(time_sec: float, conceded: bool = True) -> Pass1EventCandidate:
    return make_candidate(make_context(), "Goal", is_positive=not conceded, time_sec=time_sec)


def _judgement(
    kind: TimeAnchorType, time_sec: float, rejected: bool = False, confidence: float = 0.9
) -> StoppageJudgement:
    return StoppageJudgement(kind, time_sec, rejected, confidence)


# ------------------------------------------------------------------ cross-check rule


def test_goal_whose_stoppage_end_was_rejected_is_dropped() -> None:
    goal = _goal(60.5)
    judgements = [_judgement(START, 61.5), _judgement(END, 67.0, rejected=True)]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.events == []
    assert check.dropped == [goal]
    assert check.warnings[0].startswith(f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal")
    assert "StoppageEnd at 67.0s (confidence 0.90)" in check.warnings[0]


def test_goal_whose_stoppage_start_was_rejected_is_dropped() -> None:
    goal = _goal(1214.0)
    judgements = [_judgement(START, 1214.0, rejected=True), _judgement(END, 1223.0)]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.dropped == [goal]


@pytest.mark.parametrize(("confidence", "dropped"), [(0.8, True), (0.79, False)])
def test_weak_rejection_only_sends_the_goal_to_review(confidence: float, dropped: bool) -> None:
    goal = _goal(100.5)
    judgements = [_judgement(START, 101.5), _judgement(END, 108.0, True, confidence)]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert (goal not in check.events) is dropped
    assert (GOAL_WITHOUT_STOPPAGE_REASON in goal.review_reasons) is not dropped
    assert goal.needs_review is not dropped


def test_strongest_rejection_of_start_and_end_decides() -> None:
    goal = _goal(100.5)
    judgements = [
        _judgement(START, 101.5, rejected=True, confidence=0.5),
        _judgement(END, 108.0, rejected=True, confidence=0.95),
    ]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.dropped == [goal]
    assert check.decisions[0].rejected.anchor_type == END


def test_goal_with_a_confirmed_stoppage_is_kept() -> None:
    goal = _goal(229.0, conceded=False)

    check = cross_check_goal_stoppages(
        [goal], [_judgement(START, 230.0), _judgement(END, 255.0)], PROFILE
    )

    assert check.events == [goal]
    assert check.decisions == []
    assert goal.review_reasons == []


@pytest.mark.parametrize(
    ("start_sec", "linked"),
    [(59.5, True), (59.499, False), (65.5, True), (65.501, False)],
)
def test_own_stoppage_window_bounds_are_inclusive(start_sec: float, linked: bool) -> None:
    goal = _goal(60.5)  # window [59.5, 65.5]
    judgements = [_judgement(START, start_sec, rejected=True)]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert (check.dropped == [goal]) is linked


def test_a_rejected_end_of_another_stoppage_is_not_the_goals_own() -> None:
    goal = _goal(60.5)
    judgements = [
        _judgement(START, 61.5),
        _judgement(START, 90.0),
        _judgement(END, 95.0, rejected=True),
    ]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.events == [goal]


def test_a_goal_without_any_judged_stoppage_is_untouched() -> None:
    goal = _goal(500.0)

    check = cross_check_goal_stoppages([goal], [_judgement(END, 505.0, rejected=True)], PROFILE)

    assert check.events == [goal]


def test_non_goal_events_are_never_touched() -> None:
    steal = make_candidate(make_context(), "Steal", time_sec=60.5)
    judgements = [_judgement(START, 61.5, rejected=True)]

    check = cross_check_goal_stoppages([steal], judgements, PROFILE)

    assert check.events == [steal]


def test_cross_check_is_idempotent() -> None:
    goal, kept = _goal(100.5), _goal(229.0, conceded=False)
    judgements = [
        _judgement(START, 101.5),
        _judgement(END, 108.0, rejected=True, confidence=0.6),
        _judgement(START, 230.0),
        _judgement(END, 255.0),
    ]

    first = cross_check_goal_stoppages([goal, kept], judgements, PROFILE)
    second = cross_check_goal_stoppages(first.events, judgements, PROFILE)

    assert second.events == first.events == [goal, kept]
    assert goal.review_reasons == [GOAL_WITHOUT_STOPPAGE_REASON]


def test_neutral_profile_disables_the_cross_check() -> None:
    goal = _goal(60.5)

    check = cross_check_goal_stoppages(
        [goal], [_judgement(START, 61.5, rejected=True)], DefaultProfile()
    )

    assert check.events == [goal]


def _record(label: str, verdict: VerdictKind | None, **kwargs) -> VerdictRecord:
    values = {
        "item_id": 1,
        "is_anchor": True,
        "video_time_sec": 67.0,
        "period_number": 1,
        "label": label,
        "clip_start_sec": 64.0,
        "clip_end_sec": 82.0,
        "fps": 4,
        "status": VerdictStatus.VERDICT if verdict else VerdictStatus.MISSING,
        "verdict": verdict,
        "confidence": 0.9 if verdict else None,
    }
    values.update(kwargs)
    return VerdictRecord(**values)


def test_judgements_cover_every_submitted_stoppage_anchor() -> None:
    records = [
        _record("StoppageEnd", VerdictKind.DROP),
        _record("StoppageStart", VerdictKind.KEEP, video_time_sec=61.5),
        _record("StoppageEnd", VerdictKind.RETIME, video_time_sec=80.0),
        _record("StoppageEnd", None),
        _record("StoppageEnd", None, status=VerdictStatus.SKIPPED),
        _record("PeriodStart", VerdictKind.DROP),
        _record("EVT_18_GC_NEG", VerdictKind.DROP, is_anchor=False),
    ]

    judgements = judgements_from_records(records)

    assert [(j.anchor_type, j.video_time_sec, j.rejected, j.judged) for j in judgements] == [
        (END, 67.0, True, True),
        (START, 61.5, False, True),
        (END, 80.0, False, True),
        (END, 67.0, False, False),
        (END, 67.0, False, False),
    ]


# ------------------------------------------------------------------ two-phase stage


class _ScriptedVerifier(BaseEventVerifier):
    """Keeps everything except the anchors at ``drop_times``; records each phase."""

    def __init__(self, drop_times: tuple[float, ...] = (), fail_anchors: bool = False) -> None:
        self.calls: list[tuple[list[float], list[float]]] = []
        self._drop_times = drop_times
        self._fail_anchors = fail_anchors

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        self.calls.append(([a.video_time_sec for a in anchors], [e.video_time_sec for e in events]))
        if anchors and self._fail_anchors:
            raise RuntimeError("anchor batch exploded")
        records = [
            VerdictRecord(
                item_id=index,
                is_anchor=True,
                video_time_sec=anchor.video_time_sec,
                period_number=anchor.period_number,
                label=anchor.type.value,
                clip_start_sec=0.0,
                clip_end_sec=0.0,
                fps=4,
                status=VerdictStatus.VERDICT,
                verdict=VerdictKind.DROP
                if anchor.video_time_sec in self._drop_times
                else VerdictKind.KEEP,
                confidence=0.9,
                subject_object_id=id(anchor),
            )
            for index, anchor in enumerate(anchors, start=1)
        ]
        records += [
            VerdictRecord(
                item_id=index,
                is_anchor=False,
                video_time_sec=event.video_time_sec,
                period_number=event.period_number,
                label=event.definition.prompt_code,
                clip_start_sec=0.0,
                clip_end_sec=0.0,
                fps=4,
                status=VerdictStatus.VERDICT,
                verdict=VerdictKind.KEEP,
                confidence=0.95,
                subject_object_id=id(event),
            )
            for index, event in enumerate(events, start=1)
        ]
        return VerificationResult(
            events=list(events),
            anchors=[a for a in anchors if a.video_time_sec not in self._drop_times],
            verdicts=records,
        )


def _job(
    events: list[Pass1EventCandidate],
    anchors: list[Pass1AnchorCandidate],
    tmp_path: Path,
    max_candidates: int | None = None,
) -> VerificationJob:
    return VerificationJob(
        analysis=make_context(),
        dedup=DeduplicationResult(candidates=events, raw_count=len(events), warnings=[]),
        anchors=anchors,
        mezzanine_path=tmp_path / "mezz.mp4",
        work_dir=tmp_path,
        period_rules=RULES,
        duration_sec=DURATION_SEC,
        max_candidates=max_candidates,
    )


def _resolution(orientation: MatchOrientation = FIRST_HALF_LEFT) -> OrientationResolution:
    return OrientationResolution(orientation=orientation, timeline=None)


def _settings() -> Settings:
    return Settings(_env_file=None, gemini_api_key="", gemini_verifier_model="gemini-4-hydrogen")


def test_anchors_are_verified_before_events(tmp_path: Path) -> None:
    verifier = _ScriptedVerifier()
    goal = _goal(60.5)
    anchors = [_anchor(61.5, START), _anchor(67.0, END)]

    VerificationStage(verifier, _settings()).run(_job([goal], anchors, tmp_path), _resolution())

    assert verifier.calls == [([61.5, 67.0], []), ([], [60.5])]


def test_goal_stoppage_cross_check_runs_on_the_anchor_phase_verdicts(tmp_path: Path) -> None:
    verifier = _ScriptedVerifier(drop_times=(67.0,))
    goal, kept = _goal(60.5), _goal(229.0, conceded=False)
    anchors = [
        _anchor(61.5, START),
        _anchor(67.0, END),
        _anchor(230.0, START),
        _anchor(255.0, END),
    ]

    result = VerificationStage(verifier, _settings()).run(
        _job([goal, kept], anchors, tmp_path), _resolution()
    )

    assert result.events == [kept]
    assert any(w.startswith(GOAL_WITHOUT_STOPPAGE_REASON) for w in result.warnings)
    goal_record = next(r for r in result.verdicts if r.subject_object_id == id(goal))
    assert goal_record.survived is False
    assert [r.item_id for r in result.verdicts] == [1, 2, 3, 4, 5, 6]


def _starts() -> list[Pass1AnchorCandidate]:
    return [
        Pass1AnchorCandidate(time, number, TimeAnchorType.PERIOD_START, 0.9)
        for number, time in enumerate((10.0, 550.0, 1100.0, 1650.0), start=1)
    ]


def test_events_get_the_side_of_their_period_after_anchor_verification(tmp_path: Path) -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0)

    VerificationStage(_ScriptedVerifier(), _settings()).run(
        _job([save], _starts(), tmp_path), _resolution()
    )

    assert save.orientation_period_number == 4
    assert save.orientation_defended_side == "right"


def test_dropped_period_starts_move_events_before_the_event_phase(tmp_path: Path) -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0)
    verifier = _ScriptedVerifier(drop_times=(1100.0, 1650.0))

    VerificationStage(verifier, _settings()).run(_job([save], _starts(), tmp_path), _resolution())

    # With two false starts dropped, 1670 s belongs to period 2 (first half: defends LEFT).
    assert save.orientation_period_number == 2
    assert save.orientation_defended_side == "left"


def test_unresolved_orientation_gives_events_no_side(tmp_path: Path) -> None:
    save = make_candidate(make_context(), "Save", time_sec=1670.0)

    VerificationStage(_ScriptedVerifier(), _settings()).run(
        _job([save], _starts(), tmp_path), _resolution(MatchOrientation.unresolved(2))
    )

    assert save.orientation_defended_side is None


def test_event_phase_header_states_the_period_side_from_verified_anchors(
    tmp_path: Path,
) -> None:
    def responder(ids, contents):
        return [_verdict(item_id) for item_id in ids]

    verifier, models, _ = _verifier(responder)
    save = make_candidate(make_context(), "Save", time_sec=1670.0, attack_direction="left")

    VerificationStage(verifier, _settings()).run(_job([save], _starts(), tmp_path), _resolution())

    event_request = models.requests[-1]
    header = next(c for c in event_request if isinstance(c, str) and "candidate EVENT" in c)
    assert "period 4" in header
    assert "defends the RIGHT goal and attacks the LEFT goal" in header


def test_event_phase_gets_what_is_left_of_the_candidate_cap(tmp_path: Path) -> None:
    class _CapRecorder(_ScriptedVerifier):
        def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
            self.caps = [*getattr(self, "caps", []), kwargs.get("max_candidates")]
            return super().verify(context, events, anchors, mezzanine_path, work_dir, **kwargs)

    verifier = _CapRecorder()
    events = [_goal(500.0), _goal(600.0)]

    VerificationStage(verifier, _settings()).run(
        _job(events, _starts(), tmp_path, max_candidates=5), _resolution()
    )

    assert verifier.caps == [5, 1]


def test_events_stay_unverified_when_the_anchors_use_the_whole_cap(tmp_path: Path) -> None:
    verifier = _ScriptedVerifier()
    goal = _goal(500.0)

    result = VerificationStage(verifier, _settings()).run(
        _job([goal], _starts(), tmp_path, max_candidates=4), _resolution()
    )

    assert len(verifier.calls) == 1
    assert result.events == [goal]
    assert UNVERIFIED_REASON in goal.review_reasons
    assert any("VERIFIER_MAX_CANDIDATES=4" in w for w in result.warnings)


def test_a_failing_anchor_phase_still_verifies_the_events(tmp_path: Path) -> None:
    verifier = _ScriptedVerifier(fail_anchors=True)
    goal = _goal(500.0)
    anchors = _starts()

    result = VerificationStage(verifier, _settings()).run(
        _job([goal], anchors, tmp_path), _resolution()
    )

    assert len(verifier.calls) == 2
    assert all(a.needs_review for a in result.anchors)
    assert not any(a.verified for a in result.anchors)
    assert UNVERIFIED_REASON not in goal.review_reasons
    assert any("verification failed open" in w for w in result.warnings)


def test_without_a_verifier_nothing_changes(tmp_path: Path) -> None:
    goal = _goal(60.5)
    anchors = [_anchor(61.5, START)]

    result = VerificationStage(None, _settings()).run(
        _job([goal], anchors, tmp_path), _resolution()
    )

    assert result.events == [goal]
    assert result.anchors == anchors
    assert result.warnings == []


def test_merge_renumbers_event_items_after_the_anchor_items() -> None:
    def record(item_id: int, is_anchor: bool) -> VerdictRecord:
        return VerdictRecord(item_id, is_anchor, 1.0, 1, "x", 0.0, 1.0, 4, VerdictStatus.MISSING)

    merged = merge_phases(
        VerificationResult(events=[], anchors=[], verdicts=[record(1, True), record(2, True)]),
        VerificationResult(events=[], anchors=[], verdicts=[record(1, False)]),
    )

    assert [r.item_id for r in merged.verdicts] == [1, 2, 3]


# ------------------------------------------------------------------ clip budget


def _full_match_candidates() -> tuple[list[Pass1EventCandidate], list[Pass1AnchorCandidate]]:
    """A v3-sized full match: 74 events (10 goals, 20 possession events) and 34 anchors."""
    context = make_context()
    names = ["Goal"] * 10 + ["Steal"] * 10 + ["Save"] * 10 + ["Shot on Goal"] * 44
    events = [
        make_candidate(context, name, time_sec=20.0 + 30.0 * index)
        for index, name in enumerate(names)
    ]
    anchors = [
        Pass1AnchorCandidate(10.0 + 600.0 * n, n + 1, TimeAnchorType.PERIOD_START, 0.9)
        for n in range(4)
    ] + [
        Pass1AnchorCandidate(
            100.0 + 150.0 * n + (20.0 if n % 2 else 0.0), 1, START if n % 2 == 0 else END, 0.9
        )
        for n in range(30)
    ]
    return events, anchors


def test_full_match_clip_budget_is_logged_and_fits_the_scaled_budget(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _settings()
    limits = scale_job_limits(settings, DURATION_SEC)
    events, anchors = _full_match_candidates()
    job = _job(events, anchors, tmp_path, max_candidates=limits.verifier_max_candidates)
    stage = VerificationStage(_ScriptedVerifier(), settings)

    estimate = stage.estimate_clip_budget(job)
    with caplog.at_level(logging.INFO, logger="video_analyzer.pipeline.verification_stage"):
        result = stage.run(job, _resolution())

    assert estimate.anchor_count == 34
    assert estimate.event_count == 74
    assert estimate.call_count == 9 + 19
    assert estimate.extra_clip_sec > 0.0
    assert estimate.cost_usd is not None
    assert limits.max_cost_usd is not None
    assert estimate.cost_usd < limits.max_cost_usd
    assert any("Verifier clip budget:" in r.getMessage() for r in caplog.records)
    assert not any("VERIFIER_CLIP_BUDGET_EXCEEDED" in w for w in result.warnings)


def test_clip_budget_above_the_remaining_budget_adds_a_warning(tmp_path: Path) -> None:
    from video_analyzer.gemini.resilience import GeminiJobScope, job_scope

    events, anchors = _full_match_candidates()
    with job_scope(GeminiJobScope(max_calls=None, max_cost_usd=0.01)):
        result = VerificationStage(_ScriptedVerifier(), _settings()).run(
            _job(events, anchors, tmp_path), _resolution()
        )

    assert result.warnings[0].startswith("VERIFIER_CLIP_BUDGET_EXCEEDED: Verifier clip budget:")


# ------------------------------------------------------------------ review follow-ups


@pytest.mark.parametrize("status", [VerdictStatus.MISSING, VerdictStatus.SKIPPED])
def test_a_start_without_a_verdict_still_ends_the_goals_stoppage(status: VerdictStatus) -> None:
    goal = _goal(60.5)
    records = [
        _record("StoppageStart", VerdictKind.KEEP, video_time_sec=61.5),
        _record("StoppageStart", None, video_time_sec=90.0, status=status),
        _record("StoppageEnd", VerdictKind.DROP, video_time_sec=95.0),
    ]

    check = cross_check_goal_stoppages([goal], judgements_from_records(records), PROFILE)

    assert check.events == [goal]
    assert check.decisions == []


def test_an_unjudged_end_never_rejects_the_goal() -> None:
    goal = _goal(60.5)
    judgements = [
        _judgement(START, 61.5),
        StoppageJudgement(END, 67.0, rejected=True, confidence=0.9, judged=False),
    ]

    check = cross_check_goal_stoppages([goal], judgements, PROFILE)

    assert check.events == [goal]


class _CappedVerifier(_ScriptedVerifier):
    """Has its own configured cap and records the cap of each phase."""

    def __init__(self, cap: int | None) -> None:
        super().__init__()
        self._cap = cap
        self.caps: list[int | None] = []

    @property
    def max_candidates(self) -> int | None:
        return self._cap

    def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
        self.caps.append(kwargs.get("max_candidates"))
        return super().verify(context, events, anchors, mezzanine_path, work_dir, **kwargs)


def test_a_missing_job_cap_is_resolved_once_from_the_verifier(tmp_path: Path) -> None:
    verifier = _CappedVerifier(cap=5)
    job = _job([_goal(500.0), _goal(600.0)], _starts(), tmp_path, max_candidates=None)
    stage = VerificationStage(verifier, _settings())

    stage.run(job, _resolution())
    estimate = stage.estimate_clip_budget(job)

    assert stage.resolved_max_candidates(job) == 5
    assert verifier.caps == [5, 1]
    assert estimate.anchor_count == 4
    assert estimate.event_count == 1


def test_a_verifier_without_its_own_cap_falls_back_to_the_settings(tmp_path: Path) -> None:
    job = _job([], _starts(), tmp_path, max_candidates=None)
    settings = Settings(_env_file=None, gemini_api_key="", verifier_max_candidates=3)

    stage = VerificationStage(_CappedVerifier(cap=None), settings)

    assert stage.resolved_max_candidates(job) == 3


def test_the_job_cap_wins_over_the_verifier_cap(tmp_path: Path) -> None:
    job = _job([], _starts(), tmp_path, max_candidates=7)

    stage = VerificationStage(_CappedVerifier(cap=5), _settings())

    assert stage.resolved_max_candidates(job) == 7


def test_stage_passes_the_video_duration_to_the_verifier(tmp_path: Path) -> None:
    class _DurationRecorder(_ScriptedVerifier):
        durations: list[float | None] = []

        def verify(self, context, events, anchors, mezzanine_path, work_dir, **kwargs):
            self.durations.append(kwargs.get("duration_sec"))
            return super().verify(context, events, anchors, mezzanine_path, work_dir, **kwargs)

    verifier = _DurationRecorder()

    VerificationStage(verifier, _settings()).run(
        _job([_goal(500.0)], _starts(), tmp_path), _resolution()
    )

    assert verifier.durations == [DURATION_SEC, DURATION_SEC]
