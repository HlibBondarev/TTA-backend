"""Event-role cap roster: no goalkeeper caps on field events, only goalkeepers on theirs (#210)."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from tests.support import (
    CODE_GOALKEEPER_ERROR,
    CODE_STEAL,
    load_sample_snapshot,
    make_candidate,
    make_context,
)
from tests.test_cap_color_retry import _TwoWhitePlayersDetector
from tests.test_goalkeeper_attribution import _snapshot_with_caps
from tests.test_orchestrator_and_api import _orchestrator_with
from tests.test_verification_pipeline import _raw_event, _SingleChunkPass1
from video_analyzer.gemini.resilience import BreakerReason, GeminiCallBlockedError
from video_analyzer.pass1.models import Pass1ChunkResult
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapResolutionResult
from video_analyzer.pass2.lineup_matcher import LineupMatcher
from video_analyzer.pass2.roster_filter import role_allowed_caps, role_filtered_lineup
from video_analyzer.schemas.request import AnalyzeJobRequest, MatchSnapshot
from video_analyzer.sport import AnalysisContext, DefaultProfile, WaterPoloProfile
from video_analyzer.sport import water_polo_ids as wp

GOALKEEPER_CAPS = [1, 13]
BBOX = [0.45, 0.35, 0.55, 0.65]
FIELD_CAPS = [2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15]


def _lineup_without(caps_to_drop: list[int]) -> MatchSnapshot:
    snapshot = load_sample_snapshot()
    kept = [entry for entry in snapshot.lineup if entry.number not in caps_to_drop]
    return snapshot.model_copy(update={"lineup": kept})


def _allowed(snapshot: MatchSnapshot, event_id: Any) -> list[int]:
    return role_allowed_caps(snapshot.lineup, event_id, WaterPoloProfile())


# ----------------------------------------------------------------------- roster filter


@pytest.mark.parametrize(
    "event_id",
    [
        wp.SPRINT_WON,
        wp.SHOT_ON_GOAL,
        wp.GOAL,
        wp.STEAL,
    ],
)
def test_field_events_exclude_the_goalkeeper_caps(event_id: Any) -> None:
    allowed = _allowed(load_sample_snapshot(), event_id)

    assert allowed == FIELD_CAPS
    assert set(allowed).isdisjoint(GOALKEEPER_CAPS)


def test_goalkeeper_error_keeps_only_the_goalkeeper_caps() -> None:
    assert _allowed(load_sample_snapshot(), wp.GOALKEEPER_ERROR) == GOALKEEPER_CAPS


def test_exclusion_class_events_keep_the_whole_lineup_because_a_goalkeeper_can_be_excluded() -> (
    None
):
    snapshot = load_sample_snapshot()
    whole = sorted(entry.number for entry in snapshot.lineup)

    for event_id in (wp.EXCLUSION, wp.RED_CARD_18S, wp.RED_CARD_4MIN):
        assert _allowed(snapshot, event_id) == whole


def test_field_event_falls_back_to_the_full_lineup_when_everyone_is_a_goalkeeper() -> None:
    goalkeepers_only = _snapshot_with_caps(GOALKEEPER_CAPS)

    assert _allowed(goalkeepers_only, wp.SPRINT_WON) == GOALKEEPER_CAPS


def test_goalkeeper_event_falls_back_to_the_full_lineup_without_a_goalkeeper() -> None:
    field_only = _lineup_without(GOALKEEPER_CAPS)

    assert _allowed(field_only, wp.GOALKEEPER_ERROR) == FIELD_CAPS


def test_roster_is_never_empty_for_an_empty_lineup() -> None:
    assert role_allowed_caps([], wp.SPRINT_WON, WaterPoloProfile()) == []


def test_filtered_lineup_keeps_lineup_order_and_entries() -> None:
    lineup = load_sample_snapshot().lineup

    entries = role_filtered_lineup(lineup, wp.SPRINT_WON, WaterPoloProfile())

    assert entries == [entry for entry in lineup if entry.number not in GOALKEEPER_CAPS]


def test_neutral_profile_is_never_restricted() -> None:
    lineup = load_sample_snapshot().lineup
    whole = sorted(entry.number for entry in lineup)

    assert role_allowed_caps(lineup, wp.SPRINT_WON, DefaultProfile()) == whole
    assert role_allowed_caps(lineup, wp.SAVE, DefaultProfile()) == whole


# --------------------------------------------------------------------- lineup matcher


@pytest.fixture
def context() -> AnalysisContext:
    return make_context()


def _reading(cap: int, confidence: float = 0.95, **extra_scores: float) -> CapResolutionResult:
    scores = {cap: confidence} | {int(k.removeprefix("c")): v for k, v in extra_scores.items()}
    return CapResolutionResult(
        resolved_cap_number=cap, confidence=confidence, candidate_scores=scores
    )


def test_matcher_never_resolves_a_goalkeeper_cap_on_a_field_event(
    context: AnalysisContext,
) -> None:
    candidate = make_candidate(context, "Shot on Goal")

    outcome = LineupMatcher().resolve(candidate, _reading(13), context, 0.8)

    assert outcome.match_lineup_id is None
    assert outcome.resolved_cap_number is None
    assert outcome.needs_review is True
    assert "CAP_OUTSIDE_EVENT_ROLE" in outcome.review_reasons


def test_matcher_candidates_skip_goalkeepers_and_reranks_the_field_players(
    context: AnalysisContext,
) -> None:
    candidate = make_candidate(context, "Sprint Won")
    reading = _reading(13, 0.85, c3=0.15)

    outcome = LineupMatcher().resolve(candidate, reading, context, 0.8)

    assert [c.cap_number for c in outcome.candidate_lineup_ids] == [3]
    assert "GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT" in outcome.review_reasons


def test_matcher_confirms_a_field_player_on_a_field_event(context: AnalysisContext) -> None:
    candidate = make_candidate(context, "Steal")

    outcome = LineupMatcher().resolve(candidate, _reading(7), context, 0.8)

    assert outcome.resolved_cap_number == 7
    assert outcome.match_lineup_id is not None


def test_matcher_goalkeeper_event_rejects_a_field_player_and_lists_goalkeepers(
    context: AnalysisContext,
) -> None:
    candidate = make_candidate(context, "Goalkeeper Error", False)

    outcome = LineupMatcher().resolve(candidate, _reading(7), context, 0.8)

    assert outcome.match_lineup_id is None
    assert "GOALKEEPER_EVENT_NON_GOALKEEPER_ACTOR" in outcome.review_reasons
    assert [c.cap_number for c in outcome.candidate_lineup_ids] == GOALKEEPER_CAPS


def test_matcher_goalkeeper_event_confirms_the_goalkeeper(context: AnalysisContext) -> None:
    candidate = make_candidate(context, "Goalkeeper Error", False)

    outcome = LineupMatcher().resolve(candidate, _reading(13), context, 0.8)

    assert outcome.resolved_cap_number == 13
    assert outcome.match_lineup_id is not None


def test_matcher_without_a_reading_lists_field_players_for_a_field_event(
    context: AnalysisContext,
) -> None:
    candidate = make_candidate(context, "Steal")

    outcome = LineupMatcher().resolve(candidate, None, context, 0.8)

    caps = [c.cap_number for c in outcome.candidate_lineup_ids]
    assert caps
    assert set(caps).isdisjoint(GOALKEEPER_CAPS)


def test_lineup_candidates_filter_by_role_before_excluding_caps(
    context: AnalysisContext,
) -> None:
    field_event = make_candidate(context, "Assist")
    goalkeeper_event = make_candidate(context, "Goalkeeper Error", False)

    field = LineupMatcher().lineup_candidates(field_event, context, frozenset({2}))
    goalkeepers = LineupMatcher().lineup_candidates(goalkeeper_event, context)

    field_caps = [c.cap_number for c in field]
    assert field_caps == [3, 4, 5, 6, 7]
    assert [c.cap_number for c in goalkeepers] == GOALKEEPER_CAPS


def test_matcher_resolves_a_goalkeeper_on_a_field_event_when_the_lineup_has_no_field_player() -> (
    None
):
    context = make_context(_snapshot_with_caps(GOALKEEPER_CAPS))
    candidate = make_candidate(context, "Steal")

    outcome = LineupMatcher().resolve(candidate, _reading(1), context, 0.8)

    assert outcome.resolved_cap_number == 1
    assert outcome.match_lineup_id is not None
    assert "CAP_OUTSIDE_EVENT_ROLE" not in outcome.review_reasons


def test_matcher_flags_a_cap_shared_across_roles_instead_of_resolving_the_field_player() -> None:
    base = make_context()
    goalkeeper = next(e for e in base.lineup if e.number == 13)
    clone = goalkeeper.model_copy(update={"id": uuid4(), "number": 7})
    snapshot = base.snapshot.model_copy(update={"lineup": [*base.lineup, clone]})
    context = make_context(snapshot)
    candidate = make_candidate(context, "Steal")

    outcome = LineupMatcher().resolve(candidate, _reading(7), context, 0.8)

    assert outcome.match_lineup_id is None
    assert outcome.resolved_cap_number is None
    assert outcome.needs_review is True
    assert "DUPLICATE_CAP_NUMBER_IN_LINEUP" in outcome.review_reasons
    # The ranked candidates stay role-filtered: the goalkeeper clone is not offered.
    assert clone.id not in {c.match_lineup_id for c in outcome.candidate_lineup_ids}


# ------------------------------------------------------------------------- orchestrator


class _RecordingResolver(BaseCapResolver):
    """Records the roster of each call; reports ``colors[i]`` on call ``i`` when given."""

    def __init__(
        self,
        cap: int = 7,
        colors: tuple[str, ...] = (),
        blocked: bool = False,
    ) -> None:
        self._lock = threading.Lock()
        self._cap = cap
        self._colors = colors
        self._blocked = blocked
        self.rosters: list[list[int]] = []

    def resolve(self, selected_crops, allowed_cap_numbers, cap_color_hint=None, **_hints):
        with self._lock:
            call = len(self.rosters)
            self.rosters.append(list(allowed_cap_numbers))
        if self._blocked:
            raise GeminiCallBlockedError("pass2", BreakerReason.QUOTA_EXHAUSTED, "HTTP 429")
        color = self._colors[call % len(self._colors)] if self._colors else None
        return CapResolutionResult(
            resolved_cap_number=self._cap,
            confidence=0.95,
            candidate_scores={self._cap: 0.95},
            observed_cap_color=color,
            tile_cap_colors=(color,) if color else (),
        )


def _run(
    request: AnalyzeJobRequest,
    tmp_path: Path,
    event_codes: list[str],
    resolver: BaseCapResolver,
    **orchestrator_kwargs: Any,
):
    snapshot = _snapshot_with_caps([1, 13, 7, 10])
    request = request.model_copy(update={"match_snapshot": snapshot})
    events = [
        _raw_event(code, 40.0 + 20.0 * index, actor_bbox_normalized=BBOX)
        for index, code in enumerate(event_codes)
    ]
    orchestrator = _orchestrator_with(
        tmp_path,
        pass1=_SingleChunkPass1(Pass1ChunkResult(period_events=events)),
        cap_resolver=resolver,
        pass2_phase_b_max_concurrency=1,
        **orchestrator_kwargs,
    )
    return orchestrator.run(request)


def test_primary_ocr_receives_the_role_valid_roster_per_event(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _RecordingResolver()

    _run(sample_job_request, tmp_path, [CODE_STEAL, CODE_GOALKEEPER_ERROR], resolver)

    assert resolver.rosters == [[7, 10], [1, 13]]


def test_fallback_ocr_receives_the_role_valid_roster(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    primary = _RecordingResolver(blocked=True)
    fallback = _RecordingResolver()

    _run(
        sample_job_request,
        tmp_path,
        [CODE_STEAL, CODE_GOALKEEPER_ERROR],
        primary,
        fallback_cap_resolver=fallback,
    )

    assert primary.rosters == [[7, 10]]
    assert fallback.rosters == [[7, 10], [1, 13]]


def test_cap_color_retry_uses_the_same_role_valid_roster(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _RecordingResolver(colors=("blue", "white"))

    _run(
        sample_job_request,
        tmp_path,
        [CODE_STEAL],
        resolver,
        detector=_TwoWhitePlayersDetector(),
    )

    # The first reading fails the color guard, so the runner-up gets one retry (#208).
    assert resolver.rosters == [[7, 10], [7, 10]]
