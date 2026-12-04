"""Offline replay of chronological period segmentation on an existing draft (no API calls).

The replay rebuilds Pass 1-style anchors and events from a draft JSON file, runs the
:class:`PeriodSegmenter` and returns a copy of the draft with reassigned period numbers, ready
for the ``evaluate`` command. In oracle mode the draft's anchors are replaced by the labelled
``PeriodStart``/``PeriodEnd`` pairs of a full-match ground truth (raw labels all set to 1, since
segmentation must not depend on them).
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate, new_event_id
from video_analyzer.pass1.period_segmenter import (
    PERIOD_BOUNDARY_INFERRED,
    PeriodRules,
    PeriodSegmentationResult,
    PeriodSegmenter,
    clean_active_seconds,
)
from video_analyzer.schemas.draft import FoulImpact, TimeAnchorType
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import SportProfile

_BOUNDARY_TYPES = (TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END)
_ORACLE_RAW_LABEL = 1


@dataclass(frozen=True, slots=True)
class PeriodReplaySummary:
    """One segmented period of a replay."""

    period_number: int
    start_sec: float
    end_sec: float
    start_inferred: bool
    end_inferred: bool
    active_sec: float
    clean_time_factor: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "periodNumber": self.period_number,
            "startSec": self.start_sec,
            "endSec": self.end_sec,
            "startInferred": self.start_inferred,
            "endInferred": self.end_inferred,
            "activeSec": round(self.active_sec, 3),
            "cleanTimeFactor": (
                round(self.clean_time_factor, 4) if self.clean_time_factor is not None else None
            ),
        }


@dataclass(slots=True)
class PeriodReplay:
    """Replay outcome: the re-segmented draft payload plus a summary report."""

    draft: dict[str, Any]
    periods: list[PeriodReplaySummary] = field(default_factory=list)
    observed_boundaries: int = 0
    inferred_boundaries: int = 0
    discarded_anchors: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def zero_active_periods(self) -> list[int]:
        return [p.period_number for p in self.periods if p.active_sec <= 0.0]

    def to_dict(self) -> dict[str, Any]:
        return {
            "observedBoundaries": self.observed_boundaries,
            "inferredBoundaries": self.inferred_boundaries,
            "discardedAnchors": self.discarded_anchors,
            "zeroActivePeriods": self.zero_active_periods,
            "periods": [period.to_dict() for period in self.periods],
            "warnings": list(self.warnings),
        }


def rules_for_replay(
    profile: SportProfile, periods_count: int, period_minutes: float
) -> PeriodRules:
    """Period rules for a replay, where no match snapshot is available."""
    return PeriodRules(
        periods_count=periods_count,
        nominal_period_sec=period_minutes * 60.0,
        period_start_lead_sec=profile.period_start_lead_sec,
        breaks_sec=tuple(
            profile.break_after_period_sec(number, periods_count)
            for number in range(1, periods_count + 1)
        ),
        default_break_sec=profile.break_after_period_sec(periods_count + 1, periods_count),
    )


def oracle_boundary_anchors(truth: FullMatchGroundTruth) -> list[Pass1AnchorCandidate]:
    """Labelled period boundaries as verified anchors, all with the misleading raw label 1."""
    return [
        Pass1AnchorCandidate(
            video_time_sec=anchor.video_time_sec,
            period_number=_ORACLE_RAW_LABEL,
            type=TimeAnchorType(anchor.type),
            confidence=1.0,
            verified=True,
        )
        for anchor in truth.ground_truth_time_anchors
        if TimeAnchorType(anchor.type) in _BOUNDARY_TYPES
    ]


def replay_period_segmentation(
    draft: dict[str, Any],
    rules: PeriodRules,
    anchors: Sequence[Pass1AnchorCandidate] | None = None,
) -> PeriodReplay:
    """Re-segment ``draft`` and return the updated copy with a summary.

    Args:
        draft: A ``VideoAnalysisDraft`` JSON payload (left unchanged).
        rules: Period constraints of the match.
        anchors: Replacement anchors (oracle mode); the draft's own anchors when ``None``.

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    source_anchors = list(anchors) if anchors is not None else draft_anchor_candidates(replayed)
    events = [draft_event_candidate(item) for item in replayed.get("events", [])]
    duration = float((replayed.get("videoMetadata") or {}).get("durationSec") or 0.0)
    result = PeriodSegmenter(rules).segment(source_anchors, events, duration)
    _write_events(replayed, events)
    replayed["timeAnchors"] = [anchor_payload(anchor) for anchor in result.anchors]
    summaries = _summaries(result, rules)
    inferred = sum(int(p.start_inferred) + int(p.end_inferred) for p in summaries)
    return PeriodReplay(
        draft=replayed,
        periods=summaries,
        observed_boundaries=2 * len(summaries) - inferred,
        inferred_boundaries=inferred,
        discarded_anchors=len(result.discarded),
        warnings=list(result.warnings),
    )


def validate_draft(draft: object) -> None:
    """Reject payloads whose root, ``events`` or ``timeAnchors`` do not have a draft shape."""
    if not isinstance(draft, dict):
        raise ValueError("the draft must be a JSON object.")
    metadata = draft.get("videoMetadata", {})
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("'videoMetadata' must be a JSON object.")
    for key in ("events", "timeAnchors"):
        items = draft.get(key, [])
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError(f"'{key}' must be a list of JSON objects.")


def _was_inferred(anchor: Pass1AnchorCandidate) -> bool:
    """True for a boundary an earlier segmentation run inferred (kept in its evidence)."""
    return (anchor.evidence or "").startswith(PERIOD_BOUNDARY_INFERRED)


def draft_anchor_candidates(draft: dict[str, Any]) -> list[Pass1AnchorCandidate]:
    """Rebuild verified Pass 1-style anchors from a draft's ``timeAnchors``."""
    return [
        Pass1AnchorCandidate(
            video_time_sec=float(item["videoTimeSec"]),
            period_number=int(item.get("periodNumber") or 1),
            type=TimeAnchorType(item["type"]),
            confidence=float(item.get("confidence") or 0.0),
            needs_review=bool(item.get("needsReview")),
            evidence=item.get("evidence"),
            verified=True,
        )
        for item in draft.get("timeAnchors", [])
    ]


def draft_event_candidate(item: dict[str, Any]) -> Pass1EventCandidate:
    """Rebuild a Pass 1-style event candidate from a draft event payload.

    The candidate keeps the draft event's ``id`` (a fresh one when it is missing or not a UUID).
    """
    name = str(item.get("eventName") or item.get("promptCode") or "event")
    definition = EventDefinition(
        prompt_code=str(item.get("promptCode") or ""),
        event_definition_id=UUID(str(item["eventDefinitionId"])),
        name=name,
        short_name=name,
        is_positive=bool(item.get("isPositive")),
        is_shot=bool(item.get("isShot")),
        score=0,
        foul_impact=FoulImpact.NONE,
        penalty_duration_seconds=None,
    )
    return Pass1EventCandidate(
        video_time_sec=float(item["videoTimeSec"]),
        definition=definition,
        period_number=int(item.get("periodNumber") or 1),
        actor_bbox_normalized=item.get("actorBboxNormalized"),
        pool_zone_hint=item.get("poolZoneHint"),
        cap_color_hint=None,
        confidence=float(item.get("eventConfidence") or 0.0),
        needs_review=bool(item.get("needsReview")),
        review_reasons=list(item.get("reviewReasons") or []),
        event_id=_draft_event_id(item),
    )


def _draft_event_id(item: dict[str, Any]) -> UUID:
    try:
        return UUID(str(item["id"]))
    except (KeyError, ValueError):
        return new_event_id()


def _write_events(draft: dict[str, Any], events: Sequence[Pass1EventCandidate]) -> None:
    for item, event in zip(draft.get("events", []), events, strict=True):
        item["periodNumber"] = event.period_number
        item["needsReview"] = event.needs_review
        item["reviewReasons"] = list(event.review_reasons)


def anchor_payload(anchor: Pass1AnchorCandidate) -> dict[str, Any]:
    """Draft ``timeAnchors`` entry of ``anchor`` (with a fresh id)."""
    return {
        "id": str(uuid4()),
        "periodNumber": anchor.period_number,
        "type": anchor.type.value,
        "videoTimeSec": anchor.video_time_sec,
        "confidence": round(anchor.confidence, 4),
        "needsReview": anchor.needs_review,
        "evidence": anchor.evidence,
    }


def _summaries(result: PeriodSegmentationResult, rules: PeriodRules) -> list[PeriodReplaySummary]:
    summaries: list[PeriodReplaySummary] = []
    for period in result.periods:
        active = clean_active_seconds(
            a for a in result.anchors if a.period_number == period.period_number
        )
        summaries.append(
            PeriodReplaySummary(
                period_number=period.period_number,
                start_sec=period.start.video_time_sec,
                end_sec=period.end.video_time_sec,
                start_inferred=period.start_inferred or _was_inferred(period.start),
                end_inferred=period.end_inferred or _was_inferred(period.end),
                active_sec=active,
                clean_time_factor=rules.nominal_period_sec / active if active > 0.0 else None,
            )
        )
    return summaries
