"""What the draft is made of: the rows of the protocol, and what only the video knows."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from video_analyzer.pass1.dead_time_filter import filter_dead_time_events
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.physical_actions import (
    DEAD_TIME_ACTIONS,
    PhysicalAction,
    PhysicalEvent,
)
from video_analyzer.studio.protocol_models import CapColor, ParsedProtocolEvent, opposite_color
from video_analyzer.studio.spatial_coords import NO_PLACE, EventPlace
from video_analyzer.verifier.goal_stoppage import reconcile_post_refinement_goals


class Placement(StrEnum):
    """How a protocol row got its time in the video."""

    # The video shows the same action of the same team.
    MATCHED = "matched"
    # Estimated, from its neighbors or from something that is probably this row.
    INTERPOLATED = "interpolated"
    OUTSIDE = "outside"


@dataclass(frozen=True, slots=True)
class PlacedRow:
    """A protocol row and its place in the video.

    Attributes:
        row: Row of the protocol.
        placement: How its time was found.
        video_time_sec: Time in the review video; ``None`` if the video does not show it.
        event: The same action as seen in the video.
        is_penalty_throw: Whether the row is the goal or the miss of a penalty that another row of
            the same clean time awards.
        actor_bbox_normalized: Box of the player in a closer look at the video, which replaces
            the one of ``event``.
    """

    row: ParsedProtocolEvent
    placement: Placement
    video_time_sec: float | None = None
    event: PhysicalEvent | None = None
    is_penalty_throw: bool = False
    actor_bbox_normalized: list[float] | None = None

    def retimed(
        self,
        video_time_sec: float,
        placement: Placement,
        actor_bbox_normalized: list[float] | None = None,
    ) -> PlacedRow:
        """Return the row at another time of the video.

        Args:
            video_time_sec: New time in the review video.
            placement: How that time was found.
            actor_bbox_normalized: Box of the player at that time.
        """
        return PlacedRow(
            row=self.row,
            placement=placement,
            video_time_sec=video_time_sec,
            event=self.event,
            is_penalty_throw=self.is_penalty_throw,
            actor_bbox_normalized=actor_bbox_normalized,
        )

    @property
    def bbox(self) -> list[float] | None:
        """Box of the player at the time of the row, if the video shows that player."""
        if self.actor_bbox_normalized is not None or self.event is None:
            return self.actor_bbox_normalized
        return self.event.candidate.actor_bbox_normalized

    @property
    def place(self) -> EventPlace:
        """Where the video shows the row, from the view of the team that gets the credit."""
        if self.event is None:
            return NO_PLACE
        is_own_goal = self.event.action == PhysicalAction.OWN_GOAL
        return self.event.place.for_other_team() if is_own_goal else self.event.place

    @property
    def cap_color(self) -> CapColor | None:
        """Cap color of the team; the video tells it when the protocol is illegible."""
        if self.row.cap_color is None and self.event is not None:
            return shown_color(self.event) or credited_color(self.event)
        return self.row.cap_color


def credited_color(event: PhysicalEvent) -> CapColor | None:
    """Return the team that the protocol names for the reported cap color."""
    return _credited(event, event.acting_color)


def shown_color(event: PhysicalEvent) -> CapColor | None:
    """Return the team that the protocol names, as far as the video tells it.

    The goal where something happened tells the team better than the reported cap color.

    Returns:
        The cap color, or ``None`` if there is none or if two reports of the action disagree.
    """
    if event.color_at_goal is None and event.is_team_disputed:
        return None
    return _credited(event, event.color_at_goal or event.acting_color)


def _credited(event: PhysicalEvent, color: CapColor | None) -> CapColor | None:
    """Return the team that gets the credit; an own goal counts for the other team."""
    if event.action == PhysicalAction.OWN_GOAL and color is not None:
        return opposite_color(color)
    return color


@dataclass(slots=True)
class AlignedMatch:
    """The match after the protocol, if there is one, has corrected what was seen."""

    # Rows of the protocol in match order.
    rows: list[PlacedRow]
    # Everything that only the video knows, in time order.
    events: list[PhysicalEvent]
    anchors: list[Pass1AnchorCandidate]
    # Real goals whose team the video got wrong; they gave their time to a row of ``rows``.
    misread_goals: list[PhysicalEvent] = field(default_factory=list)
    dropped_false_goals: int = 0
    dropped_events: int = 0
    pruned_goal_stoppages: int = 0
    warnings: list[str] = field(default_factory=list)

    def count(self, placement: Placement) -> int:
        """Return how many rows got their time in one way."""
        return sum(row.placement == placement for row in self.rows)


def match_without_protocol(timeline: PhysicalTimeline, profile: SportProfile) -> AlignedMatch:
    """Keep everything seen in the video, and flag goals without a proper stoppage.

    Args:
        timeline: Everything seen in the video; doubts are added to its events.
        profile: Supplies the rules for the stoppage after a goal.
    """
    check = reconcile_post_refinement_goals(
        [event.candidate for event in timeline.events],
        timeline.anchors,
        timeline.short_stoppages,
        profile,
    )
    return AlignedMatch(
        rows=[],
        events=_events_of(timeline.events, check.events),
        anchors=check.anchors,
        pruned_goal_stoppages=sum(
            anchor.type == TimeAnchorType.STOPPAGE_START for anchor in check.removed_anchors
        ),
        warnings=check.warnings,
    )


def drop_dead_time_events(match: AlignedMatch) -> None:
    """Remove actions that were seen while the clock stood still, for example in a warm-up."""
    in_play = [e.candidate for e in match.events if e.action not in DEAD_TIME_ACTIONS]
    in_dead_time = [e.candidate for e in match.events if e.action in DEAD_TIME_ACTIONS]
    kept, warnings = filter_dead_time_events(in_play, match.anchors)
    match.events = _events_of(match.events, [*kept, *in_dead_time])
    match.warnings.extend(warnings)


def _events_of(
    events: Sequence[PhysicalEvent], candidates: Sequence[object]
) -> list[PhysicalEvent]:
    kept = {id(candidate) for candidate in candidates}
    return [event for event in events if id(event.candidate) in kept]
