"""Offline replay of the post-verification near-duplicate suppression (#203, no API calls).

The replay rebuilds event candidates from a draft JSON file and applies
:func:`suppress_duplicates` (the same rule as the pipeline) to them. Each event's verifier
confidence is its ``eventConfidence``, and its period side comes from the draft's
``diagnostics.orientation.defendedSideByPeriod``. An explicit period-1 defended side overrides
the draft's own side.

Two inputs come only from the run's debug directory. ``pass1/merged_candidates.json`` holds the
Pass 1 label-conflict groups, which gate the ``Save`` / ``Steal`` pair, and each candidate's
observed ``goal_side``, which the draft does not carry. ``pipeline/stages.json`` links those
candidates to draft event ids. Without the debug directory no conflict group is known, so a
``Save`` / ``Steal`` pair is always kept. The observed goal sides are then unavailable as well:
only the zone hints place an event at a goal, and the summary reports this limitation.

Events created by goal back-tracking are never touched: in the pipeline they are created after
the suppression. The returned draft is a copy without the removed events, plus a
``DUPLICATE_SUPPRESSED`` warning for each one; the input is never modified.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from video_analyzer.eval.period_replay import draft_event_candidate, validate_draft
from video_analyzer.pass1.models import LabelConflictGroup, Pass1EventCandidate
from video_analyzer.pipeline.orientation import MatchOrientation, annotate_events, as_goal_side
from video_analyzer.sport.profile import SportProfile
from video_analyzer.verifier.duplicate_suppression import (
    DuplicateSuppression,
    SuppressedDuplicate,
    suppress_duplicates,
)

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import MergedCandidatesArtifact, StagesArtifact

SIDE_SOURCE_DRAFT: str = "draft_orientation"
SIDE_SOURCE_HINT: str = "period1_hint"
SIDE_SOURCE_NONE: str = "unresolved"
GOAL_SIDES_UNAVAILABLE: str = (
    "observed goal sides unavailable (no --debug-dir): only zone hints place events at a goal"
)
_EVENTS_KEY = "events"


@dataclass(frozen=True, slots=True)
class ReplayedDuplicate:
    """One removed draft event and the draft event kept in its place (1-based positions)."""

    removed_index: int
    kept_index: int
    suppressed: SuppressedDuplicate

    def to_dict(self) -> dict[str, Any]:
        removed, kept = self.suppressed.removed, self.suppressed.kept
        return {
            "removedIndex": self.removed_index,
            "removedId": str(removed.event_id),
            "removedEventName": removed.definition.name,
            "removedVideoTimeSec": removed.video_time_sec,
            "removedConfidence": removed.confidence,
            "removedPoolZoneHint": removed.pool_zone_hint,
            "keptIndex": self.kept_index,
            "keptId": str(kept.event_id),
            "keptEventName": kept.definition.name,
            "keptVideoTimeSec": kept.video_time_sec,
            "keptConfidence": kept.confidence,
            "keptPoolZoneHint": kept.pool_zone_hint,
        }

    def render(self) -> str:
        removed, kept = self.suppressed.removed, self.suppressed.kept
        return (
            f"e{self.removed_index:03d} {removed.definition.name} at {removed.video_time_sec}s "
            f"({removed.confidence:.2f}, {removed.pool_zone_hint}) -> kept "
            f"e{self.kept_index:03d} {kept.definition.name} at {kept.video_time_sec}s "
            f"({kept.confidence:.2f}, {kept.pool_zone_hint})"
        )


@dataclass(slots=True)
class DuplicateReplay:
    """Suppressed draft copy plus what was removed."""

    draft: dict[str, Any]
    side_source: str
    events_before: int
    conflict_groups: int = 0
    # Events whose Pass 1 observed goal side was restored; ``None`` when none were available.
    goal_sides_restored: int | None = None
    duplicates: list[ReplayedDuplicate] = field(default_factory=list)

    @property
    def events_after(self) -> int:
        return self.events_before - len(self.duplicates)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sideSource": self.side_source,
            "conflictGroups": self.conflict_groups,
            "goalSidesRestored": self.goal_sides_restored,
            "eventsBefore": self.events_before,
            "eventsAfter": self.events_after,
            "suppressed": [item.to_dict() for item in self.duplicates],
        }

    def render_lines(self) -> list[str]:
        goal_sides = (
            GOAL_SIDES_UNAVAILABLE
            if self.goal_sides_restored is None
            else f"{self.goal_sides_restored} observed goal side(s) restored"
        )
        return [
            "Duplicate suppression replay",
            f"  Events: {self.events_before} -> {self.events_after} (sides from "
            f"{self.side_source}, {self.conflict_groups} conflict group(s))",
            f"  Note: {goal_sides}",
            *(f"    {item.render()}" for item in self.duplicates),
        ]


def replay_duplicates(
    draft: dict[str, Any],
    profile: SportProfile,
    *,
    orientation: MatchOrientation | None = None,
    conflict_groups: Sequence[Sequence[UUID]] = (),
    goal_sides: Mapping[UUID, str] | None = None,
) -> DuplicateReplay:
    """Suppress the near-duplicates of a copy of ``draft``.

    Args:
        orientation: Overrides the draft's own period sides when given.
        conflict_groups: Pass 1 label-conflict groups as draft event ids (see
            :func:`artifact_conflict_groups`); ids missing from the draft are ignored.
        goal_sides: Pass 1 observed goal side per draft event id (see
            :func:`artifact_goal_sides`); ``None`` when the run's artifacts are unavailable.

    Raises:
        ValueError: When ``draft`` is not draft-shaped.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    items: list[dict[str, Any]] = replayed.get(_EVENTS_KEY, [])
    events = [draft_event_candidate(item) for item in items]
    side_source = _annotate_sides(events, replayed, orientation)
    restored = None if goal_sides is None else _restore_goal_sides(events, goal_sides)
    groups = _groups_of(events, conflict_groups)
    suppression = suppress_duplicates(events, groups, profile)
    replay = DuplicateReplay(
        draft=replayed,
        side_source=side_source,
        events_before=len(events),
        conflict_groups=len(groups),
        goal_sides_restored=restored,
        duplicates=_replayed(events, suppression),
    )
    _apply_to_draft(replayed, items, events, suppression)
    return replay


def artifact_conflict_groups(
    merged: MergedCandidatesArtifact | None, stages: StagesArtifact | None
) -> list[list[UUID]]:
    """Conflict groups of a run as draft event ids (members that never reached it are skipped)."""
    if merged is None or stages is None:
        return []
    links = stages.draft_event_ids
    return [
        [links[member] for member in group if member in links] for group in merged.conflict_groups
    ]


def artifact_goal_sides(
    merged: MergedCandidatesArtifact | None, stages: StagesArtifact | None
) -> dict[UUID, str] | None:
    """Pass 1 observed goal side per draft event id, or ``None`` without both artifacts."""
    if merged is None or stages is None:
        return None
    links = stages.draft_event_ids
    return {
        links[record.candidate_id]: record.goal_side
        for record in merged.candidates
        if record.goal_side is not None and record.candidate_id in links
    }


def _restore_goal_sides(
    events: Sequence[Pass1EventCandidate], goal_sides: Mapping[UUID, str]
) -> int:
    """Give each event its observed goal side; return how many got one."""
    for event in events:
        event.goal_side = as_goal_side(goal_sides.get(event.event_id))
    return sum(1 for event in events if event.goal_side is not None)


def _annotate_sides(
    events: Sequence[Pass1EventCandidate],
    draft: Mapping[str, Any],
    orientation: MatchOrientation | None,
) -> str:
    """Give every event its period's defended side; return where the sides came from."""
    if orientation is not None:
        annotate_events(events, orientation)
        return SIDE_SOURCE_HINT
    sides = _draft_sides(draft)
    for event in events:
        side = sides.get(event.period_number)
        event.orientation_defended_side = side
        event.orientation_period_number = event.period_number if side is not None else None
    return SIDE_SOURCE_DRAFT if sides else SIDE_SOURCE_NONE


def _draft_sides(draft: Mapping[str, Any]) -> dict[int, str]:
    diagnostics = draft.get("diagnostics")
    orientation = diagnostics.get("orientation") if isinstance(diagnostics, dict) else None
    by_period = orientation.get("defendedSideByPeriod") if isinstance(orientation, dict) else None
    if not isinstance(by_period, dict):
        return {}
    sides: dict[int, str] = {}
    for period, value in by_period.items():
        side = as_goal_side(value if isinstance(value, str) else None)
        if side is not None and str(period).isdigit():
            sides[int(period)] = side
    return sides


def _groups_of(
    events: Sequence[Pass1EventCandidate], conflict_groups: Sequence[Sequence[UUID]]
) -> list[LabelConflictGroup]:
    by_id = {event.event_id: event for event in events}
    groups = [[by_id[item] for item in group if item in by_id] for group in conflict_groups]
    return [LabelConflictGroup(candidates=members) for members in groups if len(members) > 1]


def _replayed(
    events: Sequence[Pass1EventCandidate], suppression: DuplicateSuppression
) -> list[ReplayedDuplicate]:
    position = {id(event): index for index, event in enumerate(events, start=1)}
    return [
        ReplayedDuplicate(position[id(item.removed)], position[id(item.kept)], item)
        for item in suppression.suppressed
    ]


def _apply_to_draft(
    draft: dict[str, Any],
    items: list[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    suppression: DuplicateSuppression,
) -> None:
    removed = {id(event) for event in suppression.removed}
    draft[_EVENTS_KEY] = [
        item for item, event in zip(items, events, strict=True) if id(event) not in removed
    ]
    diagnostics = draft.setdefault("diagnostics", {})
    if isinstance(diagnostics, dict):
        diagnostics.setdefault("warnings", []).extend(suppression.warnings)
