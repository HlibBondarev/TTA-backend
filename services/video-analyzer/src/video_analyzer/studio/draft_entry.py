"""A draft event together with everything that decides about its player."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.draft_models import StudioDraftEvent, StudioEventEvidence

EventCatalog = Mapping[EventDefinitionId, EventDefinition]


@dataclass(frozen=True, slots=True)
class DraftEntry:
    """One event of the draft and the evidence behind it."""

    event: StudioDraftEvent
    evidence: StudioEventEvidence


def index_catalog(definitions: Iterable[EventDefinition]) -> EventCatalog:
    """Return the event definitions of a match by their id."""
    return {definition.event_definition_id: definition for definition in definitions}


def candidate_of(entry: DraftEntry, catalog: EventCatalog) -> Pass1EventCandidate:
    """Return a draft event in the form that the single-team pipeline works with.

    The analysis and every later re-attribution go through this function, so they judge an event
    by the same facts.

    Args:
        entry: Event that the video shows; the time of any other event is 0.
        catalog: Event definitions of the match.
    """
    event, evidence = entry.event, entry.evidence
    return Pass1EventCandidate(
        video_time_sec=event.video_time_sec or 0.0,
        definition=catalog[event.event_definition_id],
        period_number=event.period_number,
        actor_bbox_normalized=event.actor_bbox_normalized,
        pool_zone_hint=None,
        # The cap color already decided about the team. It says nothing more about the player,
        # and goalkeepers wear another one.
        cap_color_hint=None,
        confidence=event.event_confidence,
        needs_review=evidence.event_needs_review,
        review_reasons=list(evidence.event_review_reasons),
        acting_team="tracked",
        tracked_attack_direction=evidence.attack_direction,
        orientation_defended_side=evidence.defended_side,
        orientation_period_number=event.period_number if evidence.defended_side else None,
        goal_side=evidence.goal_side,
        actor_time_sec=evidence.actor_time_sec,
        event_id=event.id,
    )
