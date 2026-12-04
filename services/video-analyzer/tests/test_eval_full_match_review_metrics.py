"""Tests for the reviewer-facing full-match metrics (#200).

Covers candidate cap top-1 / top-k, back-tracked cause precision and recall, the review-reason
histogram and the false / missed anchor details. All inputs are built inline (no real labels,
no API calls).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from video_analyzer.eval.full_match import (
    CANDIDATE_TOP_K,
    FullMatchReport,
    MatchMode,
    evaluate_full_match,
    format_full_match_report,
    provenance_tags,
    reviewer_caps,
    top_candidate_caps,
)
from video_analyzer.eval.schema import (
    EvalDraft,
    EvalDraftCandidate,
    EvalDraftEvent,
    FullMatchGroundTruth,
    parse_labels,
)

ASSIST_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f50"
STEAL_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f51"
GOAL_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f57"
PLAYER_BEATEN_ID = "6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f68"
BACKTRACKED = "GOAL_CAUSE_BACKTRACKED"


def _candidates(*pairs: tuple[int | None, float | None]) -> list[EvalDraftCandidate]:
    return [EvalDraftCandidate(cap_number=cap, score=score) for cap, score in pairs]


def _truth(events: list[dict[str, Any]], anchors: list[dict[str, Any]] | None = None):
    payload = {
        "schemaVersion": "1.0-ground-truth",
        "groundTruthEvents": [
            {"source": f"row_{idx:02d}", **event} for idx, event in enumerate(events)
        ],
        "groundTruthTimeAnchors": anchors or [],
    }
    truth = parse_labels(json.dumps(payload))
    assert isinstance(truth, FullMatchGroundTruth)
    return truth


def _draft(events: list[dict[str, Any]], anchors: list[dict[str, Any]] | None = None):
    return EvalDraft.model_validate({"events": events, "timeAnchors": anchors or []})


def _evaluate(draft: EvalDraft, truth: FullMatchGroundTruth) -> FullMatchReport:
    return evaluate_full_match(draft, truth, match_mode=MatchMode.TIME)


def _pair(ratio) -> tuple[int, int]:
    return ratio.numerator, ratio.denominator


# --------------------------------------------------------------------------------------------
# Candidate caps
# --------------------------------------------------------------------------------------------


def test_top_candidate_caps_uses_scores_not_list_order() -> None:
    candidates = _candidates((4, 0.2), (11, 0.85), (7, 0.5))
    assert top_candidate_caps(candidates, 1) == {11}
    assert top_candidate_caps(candidates, 2) == {11, 7}


def test_tie_across_the_cut_off_never_counts() -> None:
    roster = _candidates((1, 0.1), (2, 0.1), (3, 0.1), (4, 0.1), (5, 0.1))
    assert top_candidate_caps(roster, 1) == frozenset()
    assert top_candidate_caps(roster, CANDIDATE_TOP_K) == frozenset()
    # A clear leader above the tied fallback scores is still the top-1.
    assert top_candidate_caps(_candidates((1, 0.6), (13, 0.4)), 1) == {1}


def test_top_candidate_caps_skips_missing_caps_and_ranks_missing_scores_last() -> None:
    candidates = _candidates((None, 0.9), (6, None), (9, 0.3))
    assert top_candidate_caps(candidates, 1) == {9}
    assert top_candidate_caps(None, 1) == frozenset()


def test_reviewer_caps_put_the_resolved_cap_first() -> None:
    event = EvalDraftEvent(
        video_time_sec=1.0,
        event_definition_id=STEAL_ID,
        resolved_cap_number=7,
        candidate_lineup_ids=_candidates((7, 0.85), (6, 0.5), (3, 0.2)),
    )
    assert reviewer_caps(event, 1) == {7}
    assert reviewer_caps(event, 3) == {7, 6, 3}


def test_resolved_cap_takes_one_of_the_k_slots() -> None:
    # The resolved cap is not among the ranked candidates: only k - 1 candidates follow it.
    event = EvalDraftEvent(
        video_time_sec=1.0,
        event_definition_id=STEAL_ID,
        resolved_cap_number=7,
        candidate_lineup_ids=_candidates((9, 0.9), (6, 0.8), (3, 0.7)),
    )
    assert reviewer_caps(event, 1) == {7}
    assert reviewer_caps(event, 3) == {7, 9, 6}
    # A tie for the last remaining slot is never a hit.
    tied = event.model_copy(
        update={"candidate_lineup_ids": _candidates((9, 0.9), (6, 0.8), (3, 0.8))}
    )
    assert reviewer_caps(tied, 3) == {7, 9}


def test_candidate_cap_metrics_share_the_cap_accuracy_denominator() -> None:
    truth = _truth(
        [
            {"videoTimeSec": 10.0, "eventDefinitionId": STEAL_ID, "capNumber": 6},
            {"videoTimeSec": 30.0, "eventDefinitionId": STEAL_ID, "capNumberCandidates": [5, 3]},
            {"videoTimeSec": 50.0, "eventDefinitionId": STEAL_ID, "capNumber": 10},
            {"videoTimeSec": 70.0, "eventDefinitionId": STEAL_ID},
        ]
    )
    draft = _draft(
        [
            # Unresolved, top-1 candidate is the labelled cap.
            {
                "videoTimeSec": 10.0,
                "eventDefinitionId": STEAL_ID,
                "candidateLineupIds": [
                    {"capNumber": 6, "score": 0.7},
                    {"capNumber": 8, "score": 0.2},
                ],
            },
            # The labelled candidate is only ranked second.
            {
                "videoTimeSec": 30.0,
                "eventDefinitionId": STEAL_ID,
                "candidateLineupIds": [
                    {"capNumber": 9, "score": 0.8},
                    {"capNumber": 3, "score": 0.6},
                ],
            },
            # Roster fallback: more tied caps than the cut-off, never a hit.
            {
                "videoTimeSec": 50.0,
                "eventDefinitionId": STEAL_ID,
                "candidateLineupIds": [
                    {"capNumber": cap, "score": 0.1} for cap in (10, 11, 12, 13, 14)
                ],
            },
            # Label without a cap: outside the denominator.
            {"videoTimeSec": 70.0, "eventDefinitionId": STEAL_ID, "resolvedCapNumber": 4},
        ]
    )

    report = _evaluate(draft, truth)

    assert _pair(report.cap_accuracy) == (0, 3)
    assert _pair(report.candidate_cap_top1) == (1, 3)
    assert _pair(report.candidate_cap_top_k) == (2, 3)


# --------------------------------------------------------------------------------------------
# Back-tracked causes and review reasons
# --------------------------------------------------------------------------------------------


def test_backtracked_cause_precision_and_recall() -> None:
    truth = _truth(
        [
            {"videoTimeSec": 100.0, "eventDefinitionId": ASSIST_ID, "isLeadToGoal": True},
            {"videoTimeSec": 102.0, "eventDefinitionId": GOAL_ID},
            {"videoTimeSec": 300.0, "eventDefinitionId": STEAL_ID, "isLeadToGoal": True},
            {"videoTimeSec": 500.0, "eventDefinitionId": GOAL_ID},
        ]
    )
    draft = _draft(
        [
            # Right cause, back-tracked.
            {"videoTimeSec": 100.0, "eventDefinitionId": ASSIST_ID, "reviewReasons": [BACKTRACKED]},
            {"videoTimeSec": 102.0, "eventDefinitionId": GOAL_ID, "reviewReasons": []},
            # Found by Pass 1, not by back-tracking: no effect on either ratio.
            {"videoTimeSec": 300.0, "eventDefinitionId": STEAL_ID, "reviewReasons": []},
            # Hallucinated cause, matched to nothing of the same definition.
            {
                "videoTimeSec": 497.0,
                "eventDefinitionId": PLAYER_BEATEN_ID,
                "reviewReasons": [BACKTRACKED, "MISSING_ACTOR_SPATIAL_HINT"],
            },
        ]
    )

    causes = _evaluate(draft, truth).backtracked_causes

    assert causes.flagged_events == 2
    assert _pair(causes.precision) == (1, 2)
    assert _pair(causes.recall) == (1, 2)


def test_review_reasons_are_counted_once_per_event_most_frequent_first() -> None:
    draft = _draft(
        [
            {
                "videoTimeSec": 1.0,
                "eventDefinitionId": STEAL_ID,
                "reviewReasons": ["LOW_CAP_CONFIDENCE", "LOW_CAP_CONFIDENCE", "B_REASON"],
            },
            {"videoTimeSec": 2.0, "eventDefinitionId": STEAL_ID, "reviewReasons": ["A_REASON"]},
            {"videoTimeSec": 3.0, "eventDefinitionId": STEAL_ID, "reviewReasons": None},
            {"videoTimeSec": 4.0, "eventDefinitionId": STEAL_ID, "reviewReasons": ["B_REASON"]},
        ]
    )

    report = _evaluate(draft, _truth([]))

    assert list(report.review_reasons.items()) == [
        ("B_REASON", 2),
        ("A_REASON", 1),
        ("LOW_CAP_CONFIDENCE", 1),
    ]


def test_drafts_without_review_fields_score_zero_without_failing() -> None:
    truth = _truth([{"videoTimeSec": 10.0, "eventDefinitionId": STEAL_ID, "capNumber": 6}])
    draft = _draft([{"videoTimeSec": 10.0, "eventDefinitionId": STEAL_ID}])

    report = _evaluate(draft, truth)

    assert _pair(report.candidate_cap_top1) == (0, 1)
    assert report.backtracked_causes.flagged_events == 0
    assert report.backtracked_causes.precision.value is None
    assert report.review_reasons == {}


# --------------------------------------------------------------------------------------------
# Anchor details
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        (
            "Goal whistle after opponent scores. | STOPPAGE_END_INFERRED: its StoppageEnd was "
            "dropped.",
            ("STOPPAGE_END_INFERRED",),
        ),
        (
            "Restart whistle. | VERIFIER_RETIMED: moved from 709.0s to 709.8s. | "
            "STOPPAGE_END_POSSIBLY_EARLY: stoppage lasted 12.5s",
            ("VERIFIER_RETIMED", "STOPPAGE_END_POSSIBLY_EARLY"),
        ),
        ("End-of-period horn sounds at 00:17", ()),
        (None, ()),
    ],
)
def test_provenance_tags_are_read_from_evidence(evidence, expected) -> None:
    assert provenance_tags(evidence) == expected


def test_false_and_missed_anchors_are_listed_in_time_order() -> None:
    truth = _truth(
        [],
        [
            {"periodNumber": 1, "type": "StoppageStart", "videoTimeSec": 230.0},
            {"periodNumber": 1, "type": "StoppageEnd", "videoTimeSec": 279.0},
            {"periodNumber": 3, "type": "StoppageStart", "videoTimeSec": 1318.0},
        ],
    )
    draft = _draft(
        [],
        [
            {
                "periodNumber": 1,
                "type": "StoppageEnd",
                "videoTimeSec": 116.0,
                "evidence": "STOPPAGE_END_INFERRED: inferred for the StoppageStart at 101.0s.",
            },
            {
                "periodNumber": 1,
                "type": "StoppageStart",
                "videoTimeSec": 101.0,
                "evidence": "Goal whistle. | STOPPAGE_END_INFERRED: its StoppageEnd was dropped.",
            },
            {"periodNumber": 1, "type": "StoppageStart", "videoTimeSec": 229.5},
            {"periodNumber": 1, "type": "StoppageEnd", "videoTimeSec": 278.0},
        ],
    )

    anchors = _evaluate(draft, truth).anchors

    assert (anchors.false_anchors, anchors.missed_anchors) == (2, 1)
    assert [(d.video_time_sec, d.type, d.provenance) for d in anchors.false_anchor_details] == [
        (101.0, "StoppageStart", ("STOPPAGE_END_INFERRED",)),
        (116.0, "StoppageEnd", ("STOPPAGE_END_INFERRED",)),
    ]
    assert [(d.video_time_sec, d.type, d.period_number) for d in anchors.missed_anchor_details] == [
        (1318.0, "StoppageStart", 3)
    ]


# --------------------------------------------------------------------------------------------
# Report rendering
# --------------------------------------------------------------------------------------------


def test_report_text_and_dict_include_the_review_metrics() -> None:
    truth = _truth(
        [{"videoTimeSec": 100.0, "eventDefinitionId": ASSIST_ID, "isLeadToGoal": True}],
        [{"periodNumber": 2, "type": "StoppageStart", "videoTimeSec": 1318.0}],
    )
    draft = _draft(
        [
            {
                "videoTimeSec": 100.0,
                "eventDefinitionId": ASSIST_ID,
                "reviewReasons": [BACKTRACKED],
                "candidateLineupIds": [{"capNumber": 6, "score": 0.9}],
            }
        ],
        [
            {
                "periodNumber": 1,
                "type": "StoppageStart",
                "videoTimeSec": 101.0,
                "evidence": "STOPPAGE_END_INFERRED: x",
            }
        ],
    )
    report = _evaluate(draft, truth)

    text = format_full_match_report(report)

    for fragment in (
        "Candidate cap top-1:        n/a (0/0)",
        f"Candidate cap top-{CANDIDATE_TOP_K}:        n/a (0/0)",
        "Back-tracked causes:        1 flagged",
        "precision:                100.0% (1/1)",
        "recall (isLeadToGoal):    100.0% (1/1)",
        "False anchors:",
        "Q1 StoppageStart 101.0s [STOPPAGE_END_INFERRED]",
        "Missed anchors:",
        "Q2 StoppageStart 1318.0s",
        "Review reasons:",
        "GOAL_CAUSE_BACKTRACKED:",
    ):
        assert fragment in text
    payload = report.to_dict()
    json.dumps(payload)
    assert payload["anchors"]["false_anchor_details"][0]["provenance"] == ("STOPPAGE_END_INFERRED",)
    assert payload["review_reasons"] == {BACKTRACKED: 1}


def test_report_text_says_none_when_nothing_is_unpaired() -> None:
    report = _evaluate(_draft([]), _truth([]))

    text = format_full_match_report(report)

    assert "False anchors:              none" in text
    assert "Missed anchors:             none" in text
    assert "Review reasons:             none" in text
