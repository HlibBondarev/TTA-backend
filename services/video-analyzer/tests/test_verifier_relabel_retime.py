"""Verifier relabel policy, per-role clip windows, anchor re-timing and prompt snapshots (#181)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.support import make_context, prompt_code_for
from tests.test_verifier import _anchor, _event, _run, _verdict, _verifier
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport import AnalysisContext, DefaultProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.profile import (
    DEFAULT_ANCHOR_CLIP_WINDOW,
    DEFAULT_EVENT_CLIP_WINDOW,
    ClipWindow,
    WaterPoloProfile,
)
from video_analyzer.verifier.apply import RetimeBounds, apply_anchor_verdict
from video_analyzer.verifier.models import (
    RETIME_REJECTED_REASON,
    UNVERIFIED_REASON,
    VerdictKind,
    VerifierVerdict,
)
from video_analyzer.verifier.prompt import (
    ClipDescriptor,
    build_clip_header,
    build_verifier_prompt,
)

CODE_SPRINT_WON = prompt_code_for("Sprint Won")
CODE_SPRINT_LOST = prompt_code_for("Sprint Lost", positive=False)
CODE_STEAL = prompt_code_for("Steal")
CODE_MISSED_SHOT = prompt_code_for("Missed Shot", positive=False)
PROFILE = WaterPoloProfile()


def _headers(request: list[Any]) -> list[str]:
    return [c for c in request if isinstance(c, str) and c.startswith("Clip ")]


# ------------------------------------------------------------------ relabel policy


def test_sprint_won_and_sprint_lost_are_a_confusable_pair_by_uuid() -> None:
    assert PROFILE.are_confusable(wp.SPRINT_WON, wp.SPRINT_LOST)
    assert PROFILE.are_confusable(wp.SPRINT_LOST, wp.SPRINT_WON)
    assert not PROFILE.relabel_changes_actor(wp.SPRINT_WON, wp.SPRINT_LOST)
    assert not PROFILE.are_confusable(wp.SPRINT_WON, wp.STEAL)


def test_sprint_won_is_relabeled_to_sprint_lost(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    def responder(ids, contents):
        return [_verdict(ids[0], verdict="relabel", relabel_prompt_code=CODE_SPRINT_LOST)]

    verifier, models, _ = _verifier(responder)
    sprint = _event(sample_context, "Sprint Won", 1174.0)
    sprint.actor_bbox_normalized = [0.4, 0.4, 0.5, 0.5]

    result = _run(verifier, sample_context, [sprint], tmp_path=tmp_path)

    assert [e.definition.prompt_code for e in result.events] == [CODE_SPRINT_LOST]
    assert result.events[0].actor_bbox_normalized == [0.4, 0.4, 0.5, 0.5]  # same swimmer
    header = _headers(models.requests[0])[0]
    assert f"Allowed relabel targets: `{CODE_SPRINT_LOST}`" in header


def test_drop_that_names_an_allowed_target_is_applied_as_a_relabel(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    def responder(ids, contents):
        return [_verdict(ids[0], verdict="drop", relabel_prompt_code=CODE_STEAL)]

    verifier, _, _ = _verifier(responder)

    result = _run(
        verifier, sample_context, [_event(sample_context, "Save", 144.0)], tmp_path=tmp_path
    )

    assert [e.definition.prompt_code for e in result.events] == [CODE_STEAL]
    assert not any("dropped" in w for w in result.warnings)


@pytest.mark.parametrize("relabel_code", [None, "", CODE_MISSED_SHOT, "EVT_UNKNOWN"])
def test_drop_without_an_allowed_target_still_drops(
    sample_context: AnalysisContext, tmp_path: Path, relabel_code: str | None
) -> None:
    def responder(ids, contents):
        return [_verdict(ids[0], verdict="drop", relabel_prompt_code=relabel_code)]

    verifier, _, _ = _verifier(responder)

    result = _run(
        verifier, sample_context, [_event(sample_context, "Save", 144.0)], tmp_path=tmp_path
    )

    assert result.events == []


# ------------------------------------------------------------------ per-role windows


@pytest.mark.parametrize(
    ("definition_id", "expected"),
    [
        (wp.GOAL, ClipWindow(3.0, 12.0)),
        (wp.GOAL_CONCEDED, ClipWindow(3.0, 12.0)),
        (wp.STEAL, ClipWindow(3.0, 4.0)),
        (wp.SAVE, ClipWindow(3.0, 4.0)),
        (wp.TURNOVER, ClipWindow(3.0, 4.0)),
        (wp.SPRINT_WON, ClipWindow(3.0, 4.0)),
        (wp.SPRINT_LOST, ClipWindow(3.0, 4.0)),
        (wp.SHOT_ON_GOAL, DEFAULT_EVENT_CLIP_WINDOW),
        (wp.EXCLUSION, DEFAULT_EVENT_CLIP_WINDOW),
    ],
)
def test_event_clip_windows_are_profile_constants_keyed_by_uuid(
    definition_id, expected: ClipWindow
) -> None:
    assert PROFILE.verifier_event_window(definition_id) == expected


@pytest.mark.parametrize(
    ("anchor_type", "expected"),
    [
        (TimeAnchorType.PERIOD_START, ClipWindow(2.0, 12.0)),
        (TimeAnchorType.STOPPAGE_END, ClipWindow(3.0, 15.0)),
        (TimeAnchorType.STOPPAGE_START, ClipWindow(2.0, 8.0)),
        (TimeAnchorType.PERIOD_END, DEFAULT_ANCHOR_CLIP_WINDOW),
    ],
)
def test_anchor_clip_windows_are_profile_constants(anchor_type, expected: ClipWindow) -> None:
    assert PROFILE.verifier_anchor_window(anchor_type) == expected


def test_neutral_profile_keeps_the_generic_windows_and_no_cross_check() -> None:
    profile = DefaultProfile()

    assert profile.verifier_event_window(wp.GOAL) == ClipWindow(3.0, 2.0)
    assert profile.verifier_anchor_window(TimeAnchorType.STOPPAGE_END) == ClipWindow(2.0, 3.0)
    assert profile.goal_stoppage_rules is None


def test_goal_clip_shows_the_centre_restart_in_the_header(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    verifier, models, ffmpeg = _verifier()

    _run(verifier, sample_context, [_event(sample_context, "Goal", 1383.0)], tmp_path=tmp_path)

    assert (ffmpeg.calls[0]["pre"], ffmpeg.calls[0]["post"]) == (3.0, 12.0)
    assert _headers(models.requests[0])[0].startswith("Clip 1 (15.0s long): candidate EVENT")


# ------------------------------------------------------------------ retime verdicts


def _stoppage_pair(end_sec: float = 67.0) -> list[Pass1AnchorCandidate]:
    return [
        _anchor(61.5, TimeAnchorType.STOPPAGE_START),
        _anchor(end_sec, TimeAnchorType.STOPPAGE_END),
    ]


def _retime_responder(offset: float | None, label: str = "StoppageEnd"):
    def responder(ids, contents):
        verdicts = []
        for header in _headers(contents):
            item_id = int(header.split()[1])
            if f"TIME ANCHOR {label}" in header:
                verdicts.append(_verdict(item_id, verdict="retime", retime_offset_sec=offset))
            else:
                verdicts.append(_verdict(item_id))
        return verdicts

    return responder


def test_stoppage_end_is_retimed_forward_within_bounds(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    verifier, models, _ = _verifier(_retime_responder(12.0))

    result = _run(verifier, sample_context, [], _stoppage_pair(), tmp_path=tmp_path)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.video_time_sec == 79.0
    assert end.verified is True
    assert "VERIFIER_RETIMED" in (end.evidence or "")
    record = next(r for r in result.verdicts if r.label == "StoppageEnd")
    assert record.verdict == VerdictKind.RETIME
    assert record.video_time_sec == 67.0
    assert record.retime_offset_sec == 12.0
    assert record.final_video_time_sec == 79.0
    header = next(h for h in _headers(models.requests[0]) if "StoppageEnd" in h)
    assert "Allowed verdicts: keep, drop or retime (forward only, at most 15.0s" in header


@pytest.mark.parametrize("offset", [15.5, 0.0, -2.0, None])
def test_stoppage_end_retime_out_of_bounds_is_rejected(
    sample_context: AnalysisContext, tmp_path: Path, offset: float | None
) -> None:
    verifier, _, _ = _verifier(_retime_responder(offset))

    result = _run(verifier, sample_context, [], _stoppage_pair(), tmp_path=tmp_path)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.video_time_sec == 67.0
    assert end.verified is False
    assert end.needs_review is True
    assert RETIME_REJECTED_REASON in (end.evidence or "")
    assert any(w.startswith(RETIME_REJECTED_REASON) for w in result.warnings)


def test_retime_never_moves_an_end_past_the_next_anchor(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    anchors = [*_stoppage_pair(), _anchor(75.0, TimeAnchorType.STOPPAGE_START)]
    verifier, models, _ = _verifier(_retime_responder(8.0))

    result = _run(verifier, sample_context, [], anchors, tmp_path=tmp_path)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.video_time_sec == 67.0  # 75.0 s would be at the next start; latest is 74.5 s
    header = next(h for h in _headers(models.requests[0]) if "StoppageEnd" in h)
    assert "at most 7.5s after the claimed moment" in header


def test_stoppage_start_cannot_be_retimed(sample_context: AnalysisContext, tmp_path: Path) -> None:
    verifier, models, _ = _verifier(_retime_responder(2.0, label="StoppageStart"))

    result = _run(verifier, sample_context, [], _stoppage_pair(), tmp_path=tmp_path)

    start = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_START)
    assert start.video_time_sec == 61.5
    assert start.verified is False
    header = next(h for h in _headers(models.requests[0]) if "StoppageStart" in h)
    assert "Allowed verdicts: keep or drop." in header
    assert "retime" not in header


def test_period_start_is_retimed_to_the_whistle(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    verifier, _, _ = _verifier(_retime_responder(0.5, label="PeriodStart"))

    result = _run(
        verifier,
        sample_context,
        [],
        [_anchor(560.0, TimeAnchorType.PERIOD_START)],
        tmp_path=tmp_path,
    )

    assert result.anchors[0].video_time_sec == 560.5
    assert result.anchors[0].verified is True


def test_retime_verdict_on_an_event_fails_open(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    def responder(ids, contents):
        return [_verdict(ids[0], verdict="retime", retime_offset_sec=3.0)]

    verifier, _, _ = _verifier(responder)
    steal = _event(sample_context, "Steal", 787.0)

    result = _run(verifier, sample_context, [steal], tmp_path=tmp_path)

    assert result.events == [steal]
    assert steal.video_time_sec == 787.0
    assert UNVERIFIED_REASON in steal.review_reasons


@pytest.mark.parametrize(("offset", "accepted"), [(30.0, True), (30.001, False)])
def test_retime_bound_is_inclusive_at_the_latest_time(offset: float, accepted: bool) -> None:
    anchor = Pass1AnchorCandidate(100.0, 1, TimeAnchorType.STOPPAGE_END, 0.9)
    verdict = VerifierVerdict(
        item_id=1, verdict=VerdictKind.RETIME, retime_offset_sec=offset, confidence=0.9
    )

    kept, _ = apply_anchor_verdict(anchor, verdict, RetimeBounds(latest_sec=130.0))

    assert kept is anchor
    assert anchor.verified is accepted
    assert anchor.video_time_sec == (round(100.0 + offset, 3) if accepted else 100.0)


def test_retime_without_bounds_is_rejected() -> None:
    anchor = Pass1AnchorCandidate(100.0, 1, TimeAnchorType.PERIOD_END, 0.9)
    verdict = VerifierVerdict(
        item_id=1, verdict=VerdictKind.RETIME, retime_offset_sec=1.0, confidence=0.9
    )

    apply_anchor_verdict(anchor, verdict)

    assert anchor.video_time_sec == 100.0
    assert anchor.needs_review is True


def test_profile_caps_retime_at_thirty_seconds() -> None:
    assert PROFILE.verifier_max_retime_sec == 30.0
    assert PROFILE.verifier_retime_anchor_types == frozenset(
        {TimeAnchorType.STOPPAGE_END, TimeAnchorType.PERIOD_START}
    )


# ------------------------------------------------------------------ always-sent early ends


def test_possibly_early_stoppage_end_is_sent_above_the_candidate_cap(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    anchors = [
        _anchor(100.0, TimeAnchorType.STOPPAGE_START),
        _anchor(110.0, TimeAnchorType.STOPPAGE_END),  # 10 s: STOPPAGE_END_POSSIBLY_EARLY
        _anchor(200.0, TimeAnchorType.STOPPAGE_START),
        _anchor(230.0, TimeAnchorType.STOPPAGE_END),  # 30 s: plausible
    ]
    verifier, _, ffmpeg = _verifier(max_candidates=1)

    result = _run(verifier, sample_context, [], anchors, tmp_path=tmp_path)

    assert sorted(call["center"] for call in ffmpeg.calls) == [100.0, 110.0]
    skipped = [r.video_time_sec for r in result.verdicts if r.status == "skipped"]
    assert skipped == [200.0, 230.0]


# ------------------------------------------------------------------ prompt snapshots


def test_stoppage_end_header_snapshot_allows_a_bounded_retime() -> None:
    header = build_clip_header(
        ClipDescriptor(
            item_id=2,
            is_anchor=True,
            label="StoppageEnd",
            period_number=1,
            candidate_offset_sec=3.0,
            clip_duration_sec=18.0,
            max_retime_offset_sec=15.0,
        )
    )

    assert header == (
        "Clip 2 (18.0s long): candidate TIME ANCHOR StoppageEnd, period 1, claimed at 3.0s into "
        "this clip. Allowed verdicts: keep, drop or retime (forward only, at most 15.0s after "
        "the claimed moment)."
    )


def test_event_header_snapshot_prefers_relabel_and_states_the_period_side() -> None:
    context = make_context()
    sprint_lost = next(d for d in context.event_catalog if d.prompt_code == CODE_SPRINT_LOST)
    header = build_clip_header(
        ClipDescriptor(
            item_id=5,
            is_anchor=False,
            label=f"`{CODE_SPRINT_WON}` (Sprint Won, POSITIVE)",
            period_number=3,
            candidate_offset_sec=3.0,
            clip_duration_sec=7.0,
            alternatives=(sprint_lost,),
            resolved_defended_side="right",
        )
    )

    assert header == (
        f"Clip 5 (7.0s long): candidate EVENT `{CODE_SPRINT_WON}` (Sprint Won, POSITIVE), "
        "period 3, claimed at 3.0s into this clip. Allowed relabel targets: "
        f"`{CODE_SPRINT_LOST}` (Sprint Lost, NEGATIVE). Prefer `relabel` over `drop` when one "
        "of these targets matches the clip. Resolved match orientation: in period 3 the "
        "tracked team defends the RIGHT goal and attacks the LEFT goal."
    )


def test_batch_prompt_states_the_relabel_retime_and_sprint_rules() -> None:
    prompt = build_verifier_prompt(make_context(), [])

    assert "3. Prefer `relabel` over `drop`: whenever one of the clip's allowed relabel " in prompt
    assert "can also be `retime`" in prompt
    assert "`retime_offset_sec`" in prompt
    assert "Never retime backwards." in prompt
    assert "### Sprint Swim-Off Check" in prompt
    assert "A candidate labeled `Sprint Won` whose sprint the opponent's swimmer won" in prompt
    assert "the tracked team LOST the sprint, so answer `relabel` with `Sprint Lost`" in prompt
    assert "A candidate labeled `Sprint Lost` whose sprint the opponent's swimmer won" in prompt
    assert "is correct: answer `keep`." in prompt
    assert "only to a target listed in the clip's allowed relabel targets" in prompt
    assert "trust it: the tracked team defends that goal" in prompt
    assert "centre restart is visible; judge the goal" not in prompt
    assert "never require it" in prompt
    assert "attack direction given for each clip" not in prompt


# ------------------------------------------------------------------ video duration bound


def _run_with_duration(verifier, context, anchors, tmp_path: Path, duration_sec: float):
    return verifier.verify(
        context,
        [],
        anchors,
        mezzanine_path=tmp_path / "mezz.mp4",
        work_dir=tmp_path,
        duration_sec=duration_sec,
    )


@pytest.mark.parametrize(("offset", "accepted"), [(2.0, True), (2.001, False), (10.0, False)])
def test_retime_never_moves_an_anchor_past_the_end_of_the_video(
    sample_context: AnalysisContext, tmp_path: Path, offset: float, accepted: bool
) -> None:
    verifier, models, _ = _verifier(_retime_responder(offset))
    anchors = [
        _anchor(230.0, TimeAnchorType.STOPPAGE_START),
        _anchor(238.0, TimeAnchorType.STOPPAGE_END),
    ]

    result = _run_with_duration(verifier, sample_context, anchors, tmp_path, 240.0)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.verified is accepted
    assert end.video_time_sec == (round(238.0 + offset, 3) if accepted else 238.0)
    assert end.needs_review is not accepted
    header = next(h for h in _headers(models.requests[0]) if "StoppageEnd" in h)
    assert "at most 2.0s after the claimed moment" in header


def test_an_anchor_at_the_end_of_the_video_cannot_be_retimed(
    sample_context: AnalysisContext, tmp_path: Path
) -> None:
    verifier, models, _ = _verifier(_retime_responder(1.0))
    anchors = [
        _anchor(230.0, TimeAnchorType.STOPPAGE_START),
        _anchor(240.0, TimeAnchorType.STOPPAGE_END),
    ]

    result = _run_with_duration(verifier, sample_context, anchors, tmp_path, 240.0)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.video_time_sec == 240.0
    assert end.verified is False
    assert end.needs_review is True
    assert RETIME_REJECTED_REASON in (end.evidence or "")
    header = next(h for h in _headers(models.requests[0]) if "StoppageEnd" in h)
    assert header.endswith("Allowed verdicts: keep or drop.")


def test_verifier_exposes_its_configured_candidate_cap() -> None:
    verifier, _, _ = _verifier(max_candidates=12)

    assert verifier.max_candidates == 12


def test_longest_profile_event_window_is_the_goal_window() -> None:
    definition_id, window = PROFILE.longest_verifier_event_window()

    assert window == ClipWindow(3.0, 12.0)
    assert PROFILE.verifier_event_window(definition_id) == window


def test_neutral_profile_longest_window_is_the_default() -> None:
    assert DefaultProfile().longest_verifier_event_window() == (None, DEFAULT_EVENT_CLIP_WINDOW)


@pytest.mark.parametrize(("offset", "accepted"), [(2.0, True), (2.001, False)])
def test_retime_ceiling_keeps_a_fractional_video_duration(
    sample_context: AnalysisContext, tmp_path: Path, offset: float, accepted: bool
) -> None:
    verifier, _, _ = _verifier(_retime_responder(offset))
    anchors = [
        _anchor(230.0, TimeAnchorType.STOPPAGE_START),
        _anchor(238.0, TimeAnchorType.STOPPAGE_END),
    ]

    result = _run_with_duration(verifier, sample_context, anchors, tmp_path, 240.0006)

    end = next(a for a in result.anchors if a.type == TimeAnchorType.STOPPAGE_END)
    assert end.verified is accepted
    assert end.video_time_sec <= 240.0006
