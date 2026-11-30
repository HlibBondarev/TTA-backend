"""Offline replay of the match orientation and polarity repair on a draft (no API calls).

The replay rebuilds event candidates from a draft JSON file (their ``periodNumber`` must already
be chronological, e.g. after ``replay-periods``), applies a given match orientation with exactly
the pipeline's rules (:func:`apply_orientation`) and returns the repaired draft copy, ready for
the ``evaluate`` command. In oracle mode the orientation comes from the ground truth's labelled
period-1 defended goal.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from video_analyzer.eval.period_replay import draft_event_candidate, validate_draft
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pipeline.orientation import (
    MatchOrientation,
    as_goal_side,
    resolve_match_orientation,
)
from video_analyzer.pipeline.orientation_stage import OrientationFinalization, apply_orientation
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import SportProfile


@dataclass(slots=True)
class OrientationReplay:
    """Replay outcome: the repaired draft payload plus the diagnostics it carries."""

    draft: dict[str, Any]
    orientation: MatchOrientation
    relabelled: int = 0
    dropped: int = 0
    flagged: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "orientation": self.orientation.to_dict(),
            "relabelled": self.relabelled,
            "dropped": self.dropped,
            "flaggedUnresolved": self.flagged,
            "warnings": list(self.warnings),
        }


def oracle_period1_defended_side(truth: FullMatchGroundTruth) -> str:
    """The labelled goal the tracked team defends in period 1.

    Raises:
        ValueError: When the ground truth has no usable period-1 side.
    """
    period1 = next((p for p in truth.periods if p.period_number == 1), None)
    side = as_goal_side(period1.tracked_defended_goal_side if period1 else None)
    if side is None:
        raise ValueError("the ground truth has no trackedDefendedGoalSide for period 1.")
    return side


def hinted_orientation(profile: SportProfile, period1_defended_side: str) -> MatchOrientation:
    """Orientation from a period-1 side, as the pipeline resolves a runtime hint."""
    return resolve_match_orientation(
        ends_swap_after_period=profile.ends_swap_after_period, hint=period1_defended_side
    )


def _catalog(
    events: list[Pass1EventCandidate], snapshot_catalog: Sequence[EventDefinition]
) -> list[EventDefinition]:
    """Relabel targets: the snapshot catalog first, then definitions present in the draft.

    Without a snapshot only the draft's own definitions are known, so a counterpart absent from
    the draft is flagged ``ORIENTATION_COUNTERPART_MISSING`` where the live stage would relabel.
    """
    unique: dict[Any, EventDefinition] = {
        item.event_definition_id: item for item in snapshot_catalog
    }
    for event in events:
        unique.setdefault(event.definition.event_definition_id, event.definition)
    return list(unique.values())


def replay_orientation(
    draft: dict[str, Any],
    profile: SportProfile,
    orientation: MatchOrientation,
    periods_count: int,
    catalog: Sequence[EventDefinition] = (),
) -> OrientationReplay:
    """Apply ``orientation`` to a copy of ``draft`` (left unchanged).

    The draft's events already passed the live dead-time filter, so every event is treated as
    live when goal twins are settled.

    Args:
        catalog: Full event catalog of the match snapshot (the live stage's relabel targets).

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    items: list[dict[str, Any]] = list(replayed.get("events", []))
    events = [draft_event_candidate(item) for item in items]
    original_ids = [event.definition.event_definition_id for event in events]
    finalization = apply_orientation(
        events, orientation, profile, _catalog(events, catalog), periods_count=periods_count
    )
    _write_events(replayed, items, events, finalization)
    for item, event, original_id in zip(items, events, original_ids, strict=True):
        if profile.relabel_changes_actor(original_id, event.definition.event_definition_id):
            _clear_attribution(item)
    diagnostics = replayed.setdefault("diagnostics", {})
    if finalization.diagnostics is not None:
        diagnostics["orientation"] = finalization.diagnostics.model_dump(mode="json", by_alias=True)
    repairs = finalization.diagnostics.repairs if finalization.diagnostics else []
    return OrientationReplay(
        draft=replayed,
        orientation=orientation,
        relabelled=sum(1 for repair in repairs if repair.action == "relabel"),
        dropped=len(events) - len(finalization.events),
        flagged=(
            finalization.diagnostics.flagged_unresolved_event_count
            if finalization.diagnostics
            else 0
        ),
        warnings=list(finalization.warnings),
    )


def _clear_attribution(item: dict[str, Any]) -> None:
    """Forget the actor of a relabel that changes the acting player (it was the old actor)."""
    item["matchLineupId"] = None
    item["resolvedCapNumber"] = None
    item["candidateLineupIds"] = []
    item["capConfidence"] = 0.0


def _write_events(
    draft: dict[str, Any],
    items: list[dict[str, Any]],
    events: list[Pass1EventCandidate],
    finalization: OrientationFinalization,
) -> None:
    survivors = {id(event) for event in finalization.events}
    kept: list[dict[str, Any]] = []
    for item, event in zip(items, events, strict=True):
        if id(event) not in survivors:
            continue
        definition = event.definition
        item["eventDefinitionId"] = str(definition.event_definition_id)
        item["promptCode"] = definition.prompt_code
        item["eventName"] = definition.name
        item["isPositive"] = definition.is_positive
        item["isShot"] = definition.is_shot
        item["needsReview"] = event.needs_review
        item["reviewReasons"] = list(event.review_reasons)
        if event.actor_bbox_normalized is None:
            item["actorBboxNormalized"] = None
        kept.append(item)
    draft["events"] = kept
