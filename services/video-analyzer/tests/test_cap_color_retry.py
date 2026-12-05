"""Tests for the single bounded cap OCR retry after an ``OCR_CAP_COLOR_MISMATCH`` (#208)."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from tests.test_orchestrator_and_api import MockDetector, _orchestrator_with
from video_analyzer.detectors.base import CanonicalRole, Detection
from video_analyzer.pass2.actor_matcher import ActorMatchResult, CandidateBreakdown, MatchedTracklet
from video_analyzer.pass2.assist_scorer_guard import RankedActor
from video_analyzer.pass2.cap_color_retry import (
    MAX_CAP_COLOR_RETRIES_PER_EVENT,
    REVIEW_OCR_CAP_COLOR_RETRY,
    CapColorRetry,
    CapColorRetryStatus,
    retry_counts,
    runner_up_actor,
)
from video_analyzer.pass2.cap_resolver import BaseCapResolver, CapResolutionResult
from video_analyzer.pass2.debug_artifacts import SUMMARY_FILENAME, Pass2Counters
from video_analyzer.pass2.failure_reasons import REVIEW_OCR_CAP_COLOR_MISMATCH
from video_analyzer.pass2.refined_matching import (
    BoxSample,
    EventHint,
    FrameEvidence,
    RefinedCandidate,
    RefinedMatch,
    TimeRefinement,
    TrackEvidence,
)
from video_analyzer.pass2.team_classifier import TeamClass, TeamEvidence
from video_analyzer.pass2.tracker import Tracklet, TrackletObservation
from video_analyzer.pipeline.orchestrator import _CapBreakerState, _CapOutcome
from video_analyzer.schemas.request import AnalyzeJobRequest
from video_analyzer.sport.profile import Pass2Window

PICK_TRACK = 1
BOX = (10.0, 10.0, 50.0, 90.0)
WHITE = "white"
BLUE = "blue"
ATTRIBUTION_WARNING = "Pass 2 actor attribution"


# ------------------------------------------------------------------ runner-up selection


def _tracklet(track_id: int) -> Tracklet:
    return Tracklet(track_id, [TrackletObservation(0, 10.0, BOX, 0.9, "White team")])


def _matched(track_id: int = PICK_TRACK) -> MatchedTracklet:
    tracklet = _tracklet(track_id)
    return MatchedTracklet(tracklet, 0.8, tracklet.observations[0])


def _breakdown(track_id: int, score: float | None, team: TeamClass) -> CandidateBreakdown:
    return CandidateBreakdown(track_id, TeamEvidence(team_class=team), final_score=score)


def _single_frame_result(*breakdowns: CandidateBreakdown) -> ActorMatchResult:
    return ActorMatchResult(matched=_matched(), breakdowns=list(breakdowns))


def test_runner_up_is_the_best_eligible_tracked_tracklet_other_than_the_pick() -> None:
    result = _single_frame_result(
        _breakdown(PICK_TRACK, 0.9, TeamClass.TRACKED),
        _breakdown(2, None, TeamClass.OPPONENT),
        _breakdown(3, 0.4, TeamClass.TRACKED),
        _breakdown(4, 0.7, TeamClass.UNKNOWN),
        _breakdown(5, 0.5, TeamClass.GOALKEEPER),
    )

    actor = runner_up_actor(result)

    assert actor == RankedActor(5, 0.5, TeamClass.GOALKEEPER)


def test_equal_runner_up_scores_go_to_the_lower_track_id() -> None:
    result = _single_frame_result(
        _breakdown(PICK_TRACK, 0.9, TeamClass.TRACKED),
        _breakdown(7, 0.5, TeamClass.TRACKED),
        _breakdown(3, 0.5, TeamClass.TRACKED),
    )

    actor = runner_up_actor(result)

    assert actor is not None
    assert actor.track_id == 3


@pytest.mark.parametrize(
    "result",
    [
        None,
        ActorMatchResult(matched=None),
        _single_frame_result(
            _breakdown(PICK_TRACK, 0.9, TeamClass.TRACKED),
            _breakdown(2, None, TeamClass.OPPONENT),
            _breakdown(3, 0.0, TeamClass.TRACKED),
        ),
    ],
)
def test_no_runner_up_without_a_pick_or_an_eligible_tracklet(result) -> None:
    assert runner_up_actor(result) is None


def test_runner_up_uses_the_refined_ranking_when_it_replaced_the_pick() -> None:
    hint = EventHint(12.0, 0.9, None, True, True, False, Pass2Window(4.0, 1.5))
    sample = (BoxSample(0, 12.0, BOX, 0.9),)
    tracks = (
        TrackEvidence(PICK_TRACK, sample, TeamClass.TRACKED),
        TrackEvidence(2, sample, TeamClass.OPPONENT),
        TrackEvidence(3, sample, TeamClass.TRACKED),
    )
    time = TimeRefinement(12.0, 11.0, "BALL_RELEASE", Pass2Window(4.0, 1.5))
    refined = RefinedMatch(
        time,
        tuple(
            RefinedCandidate(track_id, 0.0, 1.0, 1.0, 1.0, 0.1, score)
            for track_id, score in ((PICK_TRACK, 0.9), (2, 0.8), (3, 0.4))
        ),
    )
    result = ActorMatchResult(
        matched=_matched(),
        breakdowns=[_breakdown(4, 0.95, TeamClass.TRACKED)],
        frame_evidence=FrameEvidence(hint, 640, 480, tracks),
        refined=refined,
    )

    actor = runner_up_actor(result)

    assert actor == RankedActor(3, 0.4, TeamClass.TRACKED)


# ------------------------------------------------------------------ counts and debug dict


def _retry(status: CapColorRetryStatus, cap: CapResolutionResult | None = None) -> CapColorRetry:
    return CapColorRetry(RankedActor(3, 0.41234, TeamClass.TRACKED), status, cap)


def test_retry_counts_report_every_status() -> None:
    retries = [
        _retry(CapColorRetryStatus.ACCEPTED),
        _retry(CapColorRetryStatus.ACCEPTED),
        _retry(CapColorRetryStatus.FAILED),
    ]

    assert retry_counts(retries) == {"ACCEPTED": 2, "REJECTED": 0, "FAILED": 1}


def test_retry_debug_dict_carries_the_runner_up_and_its_reading() -> None:
    cap = CapResolutionResult(
        resolved_cap_number=9, confidence=0.9, observed_cap_color=WHITE, tile_cap_colors=(WHITE,)
    )

    payload = _retry(CapColorRetryStatus.ACCEPTED, cap).to_debug_dict()

    assert payload == {
        "trackId": 3,
        "matchScore": 0.4123,
        "teamClass": "tracked",
        "status": "ACCEPTED",
        "resolvedCapNumber": 9,
        "confidence": 0.9,
        "observedCapColor": WHITE,
        "tileCapColors": [WHITE],
        "error": None,
    }


def test_failed_retry_debug_dict_has_no_reading() -> None:
    retry = CapColorRetry(
        RankedActor(3, 0.4, TeamClass.TRACKED), CapColorRetryStatus.FAILED, error="boom"
    )

    payload = retry.to_debug_dict()

    assert payload["resolvedCapNumber"] is None
    assert payload["tileCapColors"] == []
    assert payload["error"] == "boom"


def test_counters_summarize_retries() -> None:
    counters = Pass2Counters()
    counters.record_retry(None)
    counters.record_retry(_retry(CapColorRetryStatus.REJECTED))

    assert counters.to_dict()["capColorRetries"] == {"ACCEPTED": 0, "REJECTED": 1, "FAILED": 0}
    assert "1 cap-color retry(ies) (0 accepted, 1 rejected, 0 failed)" in counters.summary_line()


# --------------------------------------------------------------------- orchestrator flow


class _TwoWhitePlayersDetector(MockDetector):
    """The pick at the Pass 1 box plus a white-labelled runner-up right next to it."""

    def detect(self, frame_bgr: np.ndarray) -> list[Detection]:
        h, w = frame_bgr.shape[:2]
        return [
            Detection(
                (0.45 * w, 0.35 * h, 0.55 * w, 0.65 * h), 0.91, CanonicalRole.PLAYER, "White team"
            ),
            Detection(
                (0.56 * w, 0.35 * h, 0.66 * w, 0.65 * h), 0.90, CanonicalRole.PLAYER, "White team"
            ),
        ]


class _ScriptedColorResolver(BaseCapResolver):
    """Reports ``colors[i % len(colors)]`` on call ``i``; raises on the calls in ``fail_on``.

    Phase B runs with concurrency 1 in these tests, so each event's first reading is followed
    directly by its retry and the script alternates per call.
    """

    def __init__(self, colors: tuple[str, ...], fail_on: frozenset[int] = frozenset()) -> None:
        self._lock = threading.Lock()
        self._colors = colors
        self._fail_on = fail_on
        self.calls = 0

    def resolve(self, selected_crops, allowed_cap_numbers, cap_color_hint=None, **_hints):
        with self._lock:
            call = self.calls
            self.calls += 1
        if call in self._fail_on:
            raise RuntimeError("resolver failure")
        color = self._colors[call % len(self._colors)]
        return CapResolutionResult(
            resolved_cap_number=7,
            confidence=0.95,
            candidate_scores={7: 0.95},
            observed_cap_color=color,
            tile_cap_colors=(color,),
        )


def _run(request: AnalyzeJobRequest, tmp_path: Path, resolver, **settings):
    orchestrator = _orchestrator_with(
        tmp_path,
        detector=_TwoWhitePlayersDetector(),
        cap_resolver=resolver,
        pass2_phase_b_max_concurrency=1,
        **settings,
    )
    debug_dir = tmp_path / "debug"
    return orchestrator.run(request, debug_dir=debug_dir), debug_dir


def _payloads(debug_dir: Path) -> list[dict]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(debug_dir.glob("event_*_pass2.json"))
    ]


def _ocr_events(debug_dir: Path) -> list[dict]:
    return [payload for payload in _payloads(debug_dir) if payload["ocr"] is not None]


def test_accepted_retry_ranks_the_runner_up_reading_for_review(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _ScriptedColorResolver((BLUE, WHITE))

    draft, debug_dir = _run(sample_job_request, tmp_path, resolver)

    read = _ocr_events(debug_dir)
    assert read
    assert resolver.calls == 2 * len(read)
    for payload in read:
        retry = payload["capColorRetry"]
        assert retry["status"] == "ACCEPTED"
        assert retry["trackId"] != payload["matchedTracklet"]["trackId"]
        assert retry["observedCapColor"] == WHITE
        assert REVIEW_OCR_CAP_COLOR_RETRY in payload["reviewReasons"]
    retried = [e for e in draft.events if REVIEW_OCR_CAP_COLOR_RETRY in e.review_reasons]
    assert len(retried) == len(read)
    for event in retried:
        assert event.match_lineup_id is None
        assert event.needs_review is True
        assert [c.cap_number for c in event.candidate_lineup_ids][:1] == [7]
        assert REVIEW_OCR_CAP_COLOR_MISMATCH not in event.review_reasons
    summary = json.loads((debug_dir / SUMMARY_FILENAME).read_text(encoding="utf-8"))
    assert summary["capColorRetries"] == {"ACCEPTED": len(read), "REJECTED": 0, "FAILED": 0}
    assert summary["ocrCapColorRejections"] == len(read)
    warnings = [w for w in draft.diagnostics.warnings if ATTRIBUTION_WARNING in w]
    assert f"{len(read)} cap-color retry(ies)" in warnings[0]


def test_retry_runs_at_most_once_per_event_even_when_it_is_rejected(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _ScriptedColorResolver((BLUE,))

    draft, debug_dir = _run(sample_job_request, tmp_path, resolver)

    read = _ocr_events(debug_dir)
    assert read
    assert resolver.calls == (1 + MAX_CAP_COLOR_RETRIES_PER_EVENT) * len(read)
    assert {payload["capColorRetry"]["status"] for payload in read} == {"REJECTED"}
    rejected = [e for e in draft.events if REVIEW_OCR_CAP_COLOR_MISMATCH in e.review_reasons]
    assert len(rejected) == len(read)
    assert all(e.match_lineup_id is None for e in rejected)


def test_failed_retry_keeps_the_first_mismatch_outcome(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _ScriptedColorResolver((BLUE,), fail_on=frozenset({1}))

    draft, debug_dir = _run(sample_job_request, tmp_path, resolver)

    first = _ocr_events(debug_dir)[0]
    assert first["capColorRetry"]["status"] == "FAILED"
    assert first["capColorRetry"]["error"] == "resolver failure"
    assert REVIEW_OCR_CAP_COLOR_MISMATCH in first["reviewReasons"]
    assert REVIEW_OCR_CAP_COLOR_RETRY not in first["reviewReasons"]


def test_no_retry_when_the_first_reading_has_the_expected_color(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _ScriptedColorResolver((WHITE,))

    _, debug_dir = _run(sample_job_request, tmp_path, resolver)

    read = _ocr_events(debug_dir)
    assert resolver.calls == len(read)
    assert all("capColorRetry" not in payload for payload in read)


def test_disabled_retry_never_makes_an_extra_call(
    sample_job_request: AnalyzeJobRequest, tmp_path: Path
) -> None:
    resolver = _ScriptedColorResolver((BLUE,))

    _, debug_dir = _run(sample_job_request, tmp_path, resolver, pass2_cap_color_retry=False)

    read = _ocr_events(debug_dir)
    assert resolver.calls == len(read)
    assert all("capColorRetry" not in payload for payload in read)


# ---------------------------------------------------------------------- --skip-ocr guard


def _orchestrator(tmp_path: Path, resolver):
    return _orchestrator_with(tmp_path, cap_resolver=resolver)


def test_skip_ocr_never_retries_even_with_a_prepared_runner_up(tmp_path: Path) -> None:
    resolver = _ScriptedColorResolver((WHITE,))
    orchestrator = _orchestrator(tmp_path, resolver)
    item = SimpleNamespace(
        retry_crops=object(),
        retry_actor=RankedActor(3, 0.4, TeamClass.TRACKED),
        candidate=None,
        event_index=1,
    )
    first = CapResolutionResult(resolved_cap_number=7, observed_cap_color=BLUE)
    outcome = _CapOutcome(cap_result=first)

    result = orchestrator._retry_cap_color(  # noqa: SLF001
        item, outcome, SimpleNamespace(skip_ocr=True), _CapBreakerState()
    )

    assert result.retry is None
    assert resolver.calls == 0


def test_skip_ocr_prepares_no_runner_up_crops(tmp_path: Path) -> None:
    orchestrator = _orchestrator(tmp_path, _ScriptedColorResolver((WHITE,)))
    prepared = SimpleNamespace(selected_crops=object(), tracking=object(), retry_crops=None)

    orchestrator._select_retry_crops(prepared, [], SimpleNamespace(skip_ocr=True))  # noqa: SLF001

    assert prepared.retry_crops is None
