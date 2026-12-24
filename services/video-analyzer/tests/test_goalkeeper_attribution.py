"""Deterministic goalkeeper attribution for conceded goals and saves (#180)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from tests.support import (
    CODE_EXCLUSION,
    CODE_GOAL_CONCEDED,
    CODE_SAVE,
    CODE_STEAL,
    load_sample_snapshot,
    make_candidate,
    make_context,
    with_penalty_duration,
)
from tests.test_orchestrator_and_api import MockPass1Analyzer, _orchestrator_with
from tests.test_verification_pipeline import _raw_event, _SingleChunkPass1
from video_analyzer.cli import main as cli_main
from video_analyzer.pass1.models import Pass1ChunkResult, Pass1EventCandidate
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapResolutionResult
from video_analyzer.pass2.failure_reasons import REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS
from video_analyzer.pass2.goalkeeper_attribution import (
    GoalkeeperContext,
    GoalkeeperRules,
    attribute_goalkeeper,
    collect_attributed_exclusions,
    event_review_reasons,
    exclusion_actor_id,
    recently_excluded,
)
from video_analyzer.pass2.lineup_matcher import LineupMatcher
from video_analyzer.schemas.request import (
    AnalyzeJobRequest,
    LineupEntry,
    MatchSnapshot,
    RuntimeHints,
)
from video_analyzer.sport import AnalysisContext, DefaultProfile, WaterPoloProfile
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.context import build_analysis_context

_RECENTLY_EXCLUDED = "GOALKEEPER_RECENTLY_EXCLUDED"
_MULTIPLE = "MULTIPLE_GOALKEEPERS_IN_LINEUP"
_NO_GOALKEEPER = "NO_GOALKEEPER_IN_LINEUP"
_SIDE = "OPPONENT_GOALKEEPER_SIDE"
_ASSUMED = "STARTING_GOALKEEPER_ASSUMED"


# ------------------------------------------------------------------ helpers


def _snapshot_with_caps(caps: list[int]) -> MatchSnapshot:
    """The sample snapshot restricted to ``caps``, in that order (goalkeepers are #1 and #13)."""
    snapshot = load_sample_snapshot()
    by_cap = {entry.number: entry for entry in snapshot.lineup}
    return snapshot.model_copy(update={"lineup": [by_cap[cap] for cap in caps]})


def _entry(snapshot: MatchSnapshot, cap: int) -> LineupEntry:
    return next(entry for entry in snapshot.lineup if entry.number == cap)


def _context(caps: list[int]) -> AnalysisContext:
    return make_context(_snapshot_with_caps(caps))


def _goalkeeper_context(
    context: AnalysisContext,
    *,
    starting_cap: int | None = None,
    exclusions: tuple[tuple[float, int, int], ...] | list[tuple[float, int, int]] = (),
    stoppages: dict[int, list[tuple[float, float]]] | None = None,
    lookback_sec: float | None = None,
) -> GoalkeeperContext:
    """``exclusions`` are ``(time, period, cap)`` triples attributed to that lineup entry."""
    rules = GoalkeeperRules.for_profile(context.profile)
    resolved = []
    for time_sec, period, cap in exclusions:
        event = make_candidate(context, "Exclusion", False, time_sec=time_sec)
        event.period_number = period
        resolved.append((event, _entry(context.snapshot, cap).id))
    return GoalkeeperContext(
        lineup=context.lineup,
        profile=context.profile,
        starting_goalkeeper_cap=starting_cap,
        exclusions=collect_attributed_exclusions(resolved, rules),
        stoppage_intervals=stoppages or {},
        exclusion_lookback_sec=lookback_sec,
    )


def _conceded(context: AnalysisContext, time_sec: float = 60.0) -> Pass1EventCandidate:
    return make_candidate(context, "Goal", False, time_sec=time_sec, pool_zone_hint=None)


def _caps(attribution: Any) -> list[int]:
    return [item.cap_number for item in attribution.candidate_lineup_ids]


# --------------------------------------------------------------- profile data


def test_water_polo_strict_goalkeeper_events_are_conceded_goal_and_save_only() -> None:
    profile = WaterPoloProfile()

    assert profile.strict_goalkeeper_event_ids == frozenset({wp.GOAL_CONCEDED, wp.SAVE})
    assert profile.strict_goalkeeper_event_ids <= profile.goalkeeper_event_ids
    assert not profile.is_strict_goalkeeper_event(wp.GOALKEEPER_ERROR)


def test_water_polo_exclusion_events_and_lookback() -> None:
    profile = WaterPoloProfile()

    assert profile.goalkeeper_exclusion_event_ids == frozenset({wp.EXCLUSION, wp.RED_CARD})
    assert profile.goalkeeper_exclusion_lookback_sec == pytest.approx(18.0)


@pytest.mark.parametrize(("override", "expected"), [(None, 18.0), (15.0, 15.0), (22.0, 22.0)])
def test_the_duration_of_the_match_replaces_the_default_lookback(
    override: float | None, expected: float
) -> None:
    rules = GoalkeeperRules.for_profile(WaterPoloProfile(), override)

    assert rules.exclusion_lookback_sec == pytest.approx(expected)
    assert rules.is_exclusion(wp.EXCLUSION)
    assert rules.applies_to(wp.SAVE)


def test_neutral_profile_attributes_nothing() -> None:
    rules = GoalkeeperRules.for_profile(DefaultProfile())

    assert not rules.applies_to(wp.GOAL_CONCEDED)
    assert not rules.is_exclusion(wp.EXCLUSION)


# ------------------------------------------------------- one goalkeeper


@pytest.mark.parametrize("goalkeeper_cap", [1, 13])
def test_single_goalkeeper_is_auto_confirmed_whatever_its_cap(goalkeeper_cap: int) -> None:
    context = _context([goalkeeper_cap, 2, 7])
    attribution = attribute_goalkeeper(_conceded(context), _goalkeeper_context(context))

    assert attribution.match_lineup_id == _entry(context.snapshot, goalkeeper_cap).id
    assert attribution.resolved_cap_number == goalkeeper_cap
    assert attribution.needs_review is False
    assert attribution.review_reasons == []
    assert attribution.reason_code is None
    assert attribution.auto_confirmed is True
    assert _caps(attribution) == [goalkeeper_cap]


def test_single_goalkeeper_save_is_auto_confirmed() -> None:
    context = _context([13, 4])
    save = make_candidate(context, "Save", time_sec=30.0, pool_zone_hint=None)

    attribution = attribute_goalkeeper(save, _goalkeeper_context(context))

    assert attribution.auto_confirmed is True
    assert attribution.resolved_cap_number == 13


def test_single_goalkeeper_recently_excluded_goes_to_review() -> None:
    context = _context([1, 7])
    goalkeeper_ctx = _goalkeeper_context(context, exclusions=[(50.0, 1, 1)])

    attribution = attribute_goalkeeper(_conceded(context, 60.0), goalkeeper_ctx)

    assert attribution.match_lineup_id is None
    assert attribution.needs_review is True
    assert attribution.reason_code == _RECENTLY_EXCLUDED
    assert attribution.review_reasons == [_RECENTLY_EXCLUDED]
    assert _caps(attribution) == [1]


@pytest.mark.parametrize(
    ("exclusion_time", "lookback_sec", "expected"),
    [
        (42.0, None, True),  # exactly 18.0 s before: inclusive
        (41.9, None, False),  # 18.1 s before
        (60.0, None, True),  # same timestamp
        (60.5, None, False),  # after the event
        (45.0, 15.0, True),
        (44.9, 15.0, False),
        (38.0, 22.0, True),
        (37.9, 22.0, False),
    ],
)
def test_exclusion_window_boundaries(
    exclusion_time: float, lookback_sec: float | None, expected: bool
) -> None:
    context = _context([1, 7])
    goalkeeper_ctx = _goalkeeper_context(
        context, exclusions=[(exclusion_time, 1, 1)], lookback_sec=lookback_sec
    )

    assert recently_excluded(_entry(context.snapshot, 1), _conceded(context), goalkeeper_ctx) is (
        expected
    )


def test_exclusion_window_is_measured_in_active_time() -> None:
    context = _context([1, 7])
    # 35 s of wall time, 20 s of which is a verified stoppage: 15 s of active play.
    goalkeeper_ctx = _goalkeeper_context(
        context, exclusions=[(25.0, 1, 1)], stoppages={1: [(30.0, 50.0)]}
    )

    attribution = attribute_goalkeeper(_conceded(context, 60.0), goalkeeper_ctx)

    assert attribution.reason_code == _RECENTLY_EXCLUDED


def test_stoppages_of_another_period_do_not_shorten_the_gap() -> None:
    context = _context([1, 7])
    goalkeeper_ctx = _goalkeeper_context(
        context, exclusions=[(25.0, 1, 1)], stoppages={2: [(30.0, 50.0)]}
    )

    assert attribute_goalkeeper(_conceded(context, 60.0), goalkeeper_ctx).auto_confirmed


def test_exclusion_of_a_field_player_does_not_block_the_goalkeeper() -> None:
    context = _context([1, 7])
    goalkeeper_ctx = _goalkeeper_context(context, exclusions=[(55.0, 1, 7)])

    assert attribute_goalkeeper(_conceded(context), goalkeeper_ctx).auto_confirmed


def test_exclusion_in_another_period_does_not_block_the_goalkeeper() -> None:
    context = _context([1, 7])
    goalkeeper_ctx = _goalkeeper_context(context, exclusions=[(55.0, 2, 1)])

    assert attribute_goalkeeper(_conceded(context), goalkeeper_ctx).auto_confirmed


def test_only_resolved_exclusion_class_events_are_collected() -> None:
    context = _context([1, 7])
    rules = GoalkeeperRules.for_profile(context.profile)
    goalkeeper_id = _entry(context.snapshot, 1).id
    red_card = make_candidate(context, "Red Card", False, time_sec=10.0)
    exclusion = make_candidate(context, "Exclusion", False, time_sec=20.0)
    turnover = make_candidate(context, "Turnover", False, time_sec=30.0)

    collected = collect_attributed_exclusions(
        [(red_card, goalkeeper_id), (exclusion, None), (turnover, goalkeeper_id)], rules
    )

    assert [item.video_time_sec for item in collected] == [10.0]


def test_resolved_exclusion_counts_against_its_lineup_entry() -> None:
    snapshot = load_sample_snapshot()
    resolved, other = _entry(snapshot, 1).id, _entry(snapshot, 7).id

    assert exclusion_actor_id(resolved, [other], set()) == resolved


def test_exclusion_gated_only_as_non_possession_counts_against_its_top_candidate() -> None:
    snapshot = load_sample_snapshot()
    ranked = [_entry(snapshot, 1).id, _entry(snapshot, 7).id]

    actor = exclusion_actor_id(None, ranked, {REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS})

    assert actor == ranked[0]


@pytest.mark.parametrize(
    "pass2_reasons",
    [
        set(),
        {"LOW_CAP_CONFIDENCE"},
        {REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS, "LOW_CAP_CONFIDENCE"},
        {REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS, "WEAK_ACTOR_MATCH"},
    ],
)
def test_exclusion_with_another_blocking_reason_counts_against_nobody(
    pass2_reasons: set[str],
) -> None:
    ranked = [_entry(load_sample_snapshot(), 1).id]

    assert exclusion_actor_id(None, ranked, pass2_reasons) is None


def test_gated_exclusion_without_candidates_counts_against_nobody() -> None:
    assert exclusion_actor_id(None, [], {REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS}) is None


def test_event_level_reasons_are_kept_on_an_auto_confirmed_goalkeeper() -> None:
    context = _context([1, 7])
    candidate = _conceded(context)
    candidate.confidence = 0.5
    candidate.review_reasons = ["VERIFIER_UNCERTAIN"]

    attribution = attribute_goalkeeper(candidate, _goalkeeper_context(context))

    assert attribution.resolved_cap_number == 1
    assert attribution.needs_review is True
    assert attribution.review_reasons == ["VERIFIER_UNCERTAIN", "LOW_EVENT_CONFIDENCE"]
    assert attribution.reason_code is None


def test_opponent_goalkeeper_side_still_blocks_the_auto_confirm() -> None:
    context = _context([1, 7])
    candidate = make_candidate(
        context, "Save", time_sec=30.0, pool_zone_hint="left_goal", attack_direction="left"
    )

    attribution = attribute_goalkeeper(candidate, _goalkeeper_context(context))

    assert attribution.match_lineup_id is None
    assert attribution.needs_review is True
    assert attribution.review_reasons == [_SIDE]
    assert _caps(attribution) == [1]


def test_event_review_reasons_deduplicate_pass1_reasons() -> None:
    context = _context([1])
    candidate = _conceded(context)
    candidate.review_reasons = ["A", "A", "B"]

    assert event_review_reasons(candidate) == ["A", "B"]


# ------------------------------------------------- several or no goalkeepers


def test_two_goalkeepers_without_hint_list_goalkeepers_only_in_lineup_order() -> None:
    context = _context([13, 2, 7, 1, 10])

    attribution = attribute_goalkeeper(_conceded(context), _goalkeeper_context(context))

    assert attribution.match_lineup_id is None
    assert attribution.needs_review is True
    assert attribution.reason_code == _MULTIPLE
    assert attribution.review_reasons == [_MULTIPLE]
    assert _caps(attribution) == [13, 1]
    assert {item.score for item in attribution.candidate_lineup_ids} == {0.5}


def test_two_goalkeepers_with_starting_hint_13_resolve_13_and_stay_in_review() -> None:
    context = _context([1, 2, 13, 7])

    attribution = attribute_goalkeeper(
        _conceded(context), _goalkeeper_context(context, starting_cap=13)
    )

    assert attribution.match_lineup_id == _entry(context.snapshot, 13).id
    assert attribution.resolved_cap_number == 13
    assert attribution.needs_review is True
    assert attribution.auto_confirmed is False
    assert attribution.reason_code == _ASSUMED
    assert attribution.review_reasons == [_ASSUMED, _MULTIPLE]
    assert _caps(attribution) == [13, 1]
    assert attribution.candidate_lineup_ids[0].reason == "Starting goalkeeper hint"
    assert attribution.candidate_lineup_ids[0].score > attribution.candidate_lineup_ids[1].score


def test_two_goalkeepers_with_starting_hint_1_rank_1_first() -> None:
    context = _context([13, 1, 7])

    attribution = attribute_goalkeeper(
        _conceded(context), _goalkeeper_context(context, starting_cap=1)
    )

    assert _caps(attribution) == [1, 13]
    assert attribution.resolved_cap_number == 1


def test_hinted_goalkeeper_keeps_event_level_reasons_first() -> None:
    context = _context([1, 13])
    candidate = _conceded(context)
    candidate.review_reasons = ["VERIFIER_UNCERTAIN"]

    attribution = attribute_goalkeeper(candidate, _goalkeeper_context(context, starting_cap=1))

    assert attribution.review_reasons == ["VERIFIER_UNCERTAIN", _ASSUMED, _MULTIPLE]


def test_hinted_goalkeeper_recently_excluded_is_not_resolved() -> None:
    context = _context([1, 13, 7])
    goalkeeper_ctx = _goalkeeper_context(context, starting_cap=1, exclusions=[(50.0, 1, 1)])

    attribution = attribute_goalkeeper(_conceded(context, 60.0), goalkeeper_ctx)

    assert attribution.match_lineup_id is None
    assert attribution.resolved_cap_number is None
    assert attribution.needs_review is True
    assert attribution.reason_code == _RECENTLY_EXCLUDED
    assert attribution.review_reasons == [_MULTIPLE, _RECENTLY_EXCLUDED]
    assert _caps(attribution) == [1, 13]


def test_exclusion_of_the_other_goalkeeper_does_not_block_the_hint() -> None:
    context = _context([1, 13])
    goalkeeper_ctx = _goalkeeper_context(context, starting_cap=1, exclusions=[(50.0, 1, 13)])

    attribution = attribute_goalkeeper(_conceded(context, 60.0), goalkeeper_ctx)

    assert attribution.resolved_cap_number == 1
    assert attribution.reason_code == _ASSUMED


def test_hinted_goalkeeper_with_a_side_violation_is_not_resolved() -> None:
    context = _context([1, 13])
    candidate = make_candidate(
        context, "Save", time_sec=30.0, pool_zone_hint="left_goal", attack_direction="left"
    )

    attribution = attribute_goalkeeper(candidate, _goalkeeper_context(context, starting_cap=1))

    assert attribution.match_lineup_id is None
    assert attribution.resolved_cap_number is None
    assert attribution.needs_review is True
    assert attribution.reason_code == _MULTIPLE
    assert attribution.review_reasons == [_SIDE, _MULTIPLE]
    assert _caps(attribution) == [1, 13]


def test_hint_not_in_the_lineup_resolves_nothing() -> None:
    context = _context([1, 13, 7])

    attribution = attribute_goalkeeper(
        _conceded(context), _goalkeeper_context(context, starting_cap=7)
    )

    assert attribution.match_lineup_id is None
    assert attribution.reason_code == _MULTIPLE
    assert attribution.review_reasons == [_MULTIPLE]
    assert _caps(attribution) == [1, 13]
    assert {item.score for item in attribution.candidate_lineup_ids} == {0.5}


def test_single_goalkeeper_ignores_the_starting_hint() -> None:
    context = _context([1, 7])

    attribution = attribute_goalkeeper(
        _conceded(context), _goalkeeper_context(context, starting_cap=13)
    )

    assert attribution.auto_confirmed is True
    assert attribution.resolved_cap_number == 1
    assert attribution.reason_code is None


def test_no_goalkeeper_goes_to_review_without_candidates() -> None:
    context = _context([2, 7, 10])

    attribution = attribute_goalkeeper(_conceded(context), _goalkeeper_context(context))

    assert attribution.match_lineup_id is None
    assert attribution.needs_review is True
    assert attribution.reason_code == _NO_GOALKEEPER
    assert attribution.candidate_lineup_ids == []


def test_debug_summary_reports_the_decision() -> None:
    context = _context([1, 13])
    attribution = attribute_goalkeeper(_conceded(context), _goalkeeper_context(context))

    assert attribution.to_debug_dict() == {
        "reasonCode": _MULTIPLE,
        "matchLineupId": None,
        "resolvedCapNumber": None,
        "candidateCaps": [1, 13],
        "autoConfirmed": False,
    }


def test_debug_summary_reports_the_assumed_starting_goalkeeper() -> None:
    context = _context([1, 13])
    attribution = attribute_goalkeeper(
        _conceded(context), _goalkeeper_context(context, starting_cap=1)
    )

    assert attribution.to_debug_dict() == {
        "reasonCode": _ASSUMED,
        "matchLineupId": str(_entry(context.snapshot, 1).id),
        "resolvedCapNumber": 1,
        "candidateCaps": [1, 13],
        "autoConfirmed": False,
    }


def test_lineup_matcher_fallback_never_offers_field_players_for_a_conceded_goal() -> None:
    context = _context([7, 13, 2, 1])

    outcome = LineupMatcher().resolve(_conceded(context), None, context, 0.8)

    assert [item.cap_number for item in outcome.candidate_lineup_ids] == [13, 1]


# ------------------------------------------------------------ runtime hint


def _request(sample_job_request: AnalyzeJobRequest, cap: int | None, caps: list[int]) -> Any:
    payload = sample_job_request.model_dump(mode="json", by_alias=True)
    payload["matchSnapshot"] = _snapshot_with_caps(caps).model_dump(mode="json", by_alias=True)
    payload["runtimeHints"]["startingGoalkeeperCapNumber"] = cap
    return AnalyzeJobRequest.model_validate(payload)


@pytest.mark.parametrize("cap", [1, 13])
def test_starting_goalkeeper_hint_matching_a_goalkeeper_is_accepted(
    sample_job_request: AnalyzeJobRequest, cap: int
) -> None:
    request = _request(sample_job_request, cap, [1, 7, 13])

    assert request.runtime_hints.starting_goalkeeper_cap_number == cap


@pytest.mark.parametrize(("cap", "caps"), [(7, [1, 7, 13]), (99, [1, 13]), (1, [13, 7])])
def test_invalid_starting_goalkeeper_hint_is_rejected(
    sample_job_request: AnalyzeJobRequest, cap: int, caps: list[int]
) -> None:
    with pytest.raises(ValidationError, match="startingGoalkeeperCapNumber"):
        _request(sample_job_request, cap, caps)


def test_build_analysis_context_rejects_an_invalid_hint() -> None:
    with pytest.raises(ValueError, match="does not match a goalkeeper"):
        build_analysis_context(
            load_sample_snapshot(), RuntimeHints(starting_goalkeeper_cap_number=7)
        )


def test_analyze_cli_rejects_an_invalid_starting_goalkeeper_cap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    video = tmp_path / "match.mp4"
    video.write_bytes(b"video")
    snapshot = Path(__file__).resolve().parents[1] / "sample_snapshots"
    exit_code = cli_main(
        [
            "analyze",
            "--video",
            str(video),
            "--snapshot",
            str(snapshot / "waterpolo_default_snapshot.json"),
            "--out",
            str(tmp_path / "draft.json"),
            "--starting-gk-cap",
            "7",
        ]
    )

    assert exit_code == 2
    assert "startingGoalkeeperCapNumber 7" in capsys.readouterr().err


# ------------------------------------------------------------- pipeline


class _ScriptedCapResolver(BaseCapResolver):
    """Returns the same cap for every call and counts the calls."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.calls = 0

    def resolve(self, selected_crops, allowed_cap_numbers, cap_color_hint=None, **_hints):
        self.calls += 1
        return CapResolutionResult(
            resolved_cap_number=self.cap, confidence=0.95, candidate_scores={self.cap: 0.95}
        )


def _run(
    sample_job_request: AnalyzeJobRequest,
    tmp_path: Path,
    events: list[Any],
    caps: list[int],
    resolver: BaseCapResolver,
    debug_dir: Path | None = None,
    exclusion_sec: int | None = 18,
) -> Any:
    snapshot = with_penalty_duration(_snapshot_with_caps(caps), exclusion_sec)
    request = sample_job_request.model_copy(update={"match_snapshot": snapshot})
    pass1 = _SingleChunkPass1(Pass1ChunkResult(period_events=events))
    orchestrator = _orchestrator_with(tmp_path, pass1=pass1, cap_resolver=resolver)
    return orchestrator.run(request, debug_dir=debug_dir)


def test_pipeline_auto_confirms_the_single_goalkeeper_without_crops_or_ocr(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    # e20/e59 shape: spatial matching would read field player #7 on the goalkeeper event.
    resolver = _ScriptedCapResolver(7)
    events = [
        _raw_event(CODE_STEAL, 40.0, actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
        _raw_event(CODE_GOAL_CONCEDED, 60.0, actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
    ]

    draft = _run(sample_job_request, tmp_path, events, [13, 7, 10], resolver)

    conceded = draft.events[1]
    assert resolver.calls == 1
    assert draft.diagnostics.pass2_windows_processed == 1
    assert conceded.resolved_cap_number == 13
    assert conceded.needs_review is False
    assert conceded.review_reasons == []
    assert conceded.cap_confidence is None
    assert [c.cap_number for c in conceded.candidate_lineup_ids] == [13]


def test_pipeline_sends_the_goalkeeper_to_review_after_its_exclusion(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    events = [
        _raw_event(CODE_EXCLUSION, 50.0, actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
        _raw_event(CODE_SAVE, 60.0),
    ]

    draft = _run(sample_job_request, tmp_path, events, [1, 7], _ScriptedCapResolver(1))

    exclusion, save = draft.events
    # The exclusion itself stays in review (#235) but still counts against the goalkeeper.
    assert exclusion.match_lineup_id is None
    assert exclusion.review_reasons == [REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS]
    assert [c.cap_number for c in exclusion.candidate_lineup_ids] == [1]
    assert save.match_lineup_id is None
    assert save.needs_review is True
    assert save.review_reasons == [_RECENTLY_EXCLUDED]


@pytest.mark.parametrize(
    ("exclusion_sec", "reasons"),
    [(22, [_RECENTLY_EXCLUDED]), (15, []), (None, [])],
    ids=["longer", "shorter", "default"],
)
def test_pipeline_takes_the_exclusion_duration_from_the_snapshot(
    sample_job_request: AnalyzeJobRequest,
    tmp_path: Path,
    exclusion_sec: int | None,
    reasons: list[str],
) -> None:
    # The save comes 20 s of active play after the exclusion of the goalkeeper.
    events = [
        _raw_event(CODE_EXCLUSION, 40.0, actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
        _raw_event(CODE_SAVE, 60.0),
    ]
    resolver = _ScriptedCapResolver(1)

    draft = _run(
        sample_job_request, tmp_path, events, [1, 7], resolver, exclusion_sec=exclusion_sec
    )

    assert draft.events[1].review_reasons == reasons


def test_pipeline_ignores_an_exclusion_of_a_field_player(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    events = [
        _raw_event(CODE_EXCLUSION, 50.0, actor_bbox_normalized=[0.45, 0.35, 0.55, 0.65]),
        _raw_event(CODE_SAVE, 60.0),
    ]

    draft = _run(sample_job_request, tmp_path, events, [1, 7], _ScriptedCapResolver(7))

    assert draft.events[0].match_lineup_id is None
    assert [c.cap_number for c in draft.events[0].candidate_lineup_ids] == [7]
    assert draft.events[1].resolved_cap_number == 1
    assert draft.events[1].needs_review is False


def test_pipeline_resolves_the_hinted_goalkeeper_in_review_with_two_goalkeepers(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    request = sample_job_request.model_copy(
        update={
            "runtime_hints": sample_job_request.runtime_hints.model_copy(
                update={"starting_goalkeeper_cap_number": 13}
            )
        }
    )
    pass1 = _SingleChunkPass1(Pass1ChunkResult(period_events=[_raw_event(CODE_SAVE, 60.0)]))
    resolver = _ScriptedCapResolver(7)

    draft = _orchestrator_with(tmp_path, pass1=pass1, cap_resolver=resolver).run(request)

    save = draft.events[0]
    assert resolver.calls == 0
    assert save.needs_review is True
    assert save.resolved_cap_number == 13
    assert save.review_reasons == [_ASSUMED, _MULTIPLE]
    assert [c.cap_number for c in save.candidate_lineup_ids] == [13, 1]


def test_pipeline_writes_the_goalkeeper_decision_to_the_debug_json(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    debug_dir = tmp_path / "debug"
    orchestrator = _orchestrator_with(tmp_path, pass1=MockPass1Analyzer())

    orchestrator.run(sample_job_request, debug_dir=debug_dir)

    record = json.loads((debug_dir / "event_002_pass2.json").read_text(encoding="utf-8"))
    assert record["goalkeeperAttribution"]["reasonCode"] == _MULTIPLE
    assert record["goalkeeperAttribution"]["candidateCaps"] == [1, 13]
    assert record["ocr"] is None
    assert "goalkeeperAttribution" not in json.loads(
        (debug_dir / "event_001_pass2.json").read_text(encoding="utf-8")
    )
