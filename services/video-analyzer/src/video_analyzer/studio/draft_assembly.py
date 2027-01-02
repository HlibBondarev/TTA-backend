"""Turns the aligned match into the events of both teams, still without their players."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import MappingProxyType
from typing import Any
from uuid import uuid4

from video_analyzer.pass1.goal_linker import GoalLinkRules, link_goals
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.pass2.auto_confirm_gates import conflicting_event_indices
from video_analyzer.pipeline.orientation import opposite_side
from video_analyzer.pipeline.timestamp_aligner import to_utc_timestamp
from video_analyzer.sport import water_polo_ids as wp
from video_analyzer.sport.context import AnalysisContext
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.studio.aligned_match import AlignedMatch, PlacedRow, Placement
from video_analyzer.studio.draft_entry import DraftEntry, candidate_of, index_catalog
from video_analyzer.studio.draft_models import (
    SOURCE_PROTOCOL,
    SOURCE_PROTOCOL_MIRRORED,
    SOURCE_VISUAL,
    StudioCapColors,
    StudioDraftEvent,
    StudioEventEvidence,
    StudioReviewReason,
)
from video_analyzer.studio.event_times import times_outside_video
from video_analyzer.studio.match_clock import MatchPeriods
from video_analyzer.studio.pass1_dual import TeamView, analysed_sides, project_action
from video_analyzer.studio.physical_actions import (
    ACTION_RULES,
    PhysicalAction,
    PhysicalEvent,
)
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import (
    GUEST,
    HOME,
    WHITE,
    ParsedProtocolEvent,
    ProtocolActionCode,
    TeamSide,
)
from video_analyzer.studio.spatial_coords import (
    EventPlace,
    EventPlacer,
    coordinates_of,
    share_places_by_proximity,
)

_PLACEMENT_REASONS = {
    Placement.INTERPOLATED: StudioReviewReason.PROTOCOL_TIME_INTERPOLATED,
    Placement.OUTSIDE: StudioReviewReason.OUTSIDE_VIDEO_COVERAGE,
}
# What the other team gets for a foul of the protocol, which only names the player who fouled.
_EARNED_FOULS: Mapping[ProtocolActionCode, EventDefinitionId | None] = MappingProxyType(
    {
        ProtocolActionCode.EXCLUSION: ACTION_RULES[PhysicalAction.EXCLUSION].mirrored,
        ProtocolActionCode.PENALTY: ACTION_RULES[PhysicalAction.PENALTY_FOUL].mirrored,
    }
)


@dataclass(frozen=True, slots=True)
class _Moment:
    """When an event happened: in the video, for TTA and on the match clock."""

    period_number: int
    video_time_sec: float | None
    timestamp: datetime
    clean_sec: int | None = None


@dataclass(frozen=True, slots=True)
class _Deed:
    """What the acting team did, and where."""

    definition_id: EventDefinitionId
    place: EventPlace


class DraftAssembler:
    """Builds the draft events of one analysis."""

    def __init__(
        self,
        project: StudioProject,
        colors: StudioCapColors,
        context: AnalysisContext,
        periods: MatchPeriods,
        video_start_utc: datetime,
    ) -> None:
        """Prepare the assembly.

        Args:
            project: Supplies the teams and the analysed sides.
            colors: Cap colors of the teams.
            context: Supplies the event definitions and the sport profile.
            periods: Periods that the video shows.
            video_start_utc: Time of the first frame of the review video.
        """
        teams = project.studio_snapshot.teams
        self._team_ids = {HOME: teams.home.id, GUEST: teams.guest.id}
        self._sides = analysed_sides(project)
        self._colors = colors
        self._profile = context.profile
        self._catalog = index_catalog(context.event_catalog)
        snapshot = project.studio_snapshot
        self._pairs = snapshot.event_definition_pairs
        self._placer = EventPlacer(snapshot.sport_configuration.field_length, self._pairs)
        self._periods = periods
        self._video_start_utc = to_utc_timestamp(video_start_utc, 0.0)

    def assemble(self, match: AlignedMatch) -> list[DraftEntry]:
        """Return the events of the analysed teams in chronological order.

        Args:
            match: Aligned match; a row or an action without a team only adds a warning.
        """
        shown = [r.video_time_sec for r in match.rows if r.video_time_sec is not None]
        shown += [event.video_time_sec for event in match.events]
        hidden = times_outside_video(match.rows, self._periods, shown)
        entries: list[DraftEntry] = []
        for placed in match.rows:
            entries += self._from_row(placed, hidden, match.warnings)
        for event in match.events:
            entries += self._from_video(event, match.warnings)
        entries.sort(key=lambda entry: entry.event.event_timestamp)
        # What the other team did may tell the place even if only one team is analysed.
        share_places_by_proximity([entry.event for entry in entries], self._pairs)
        entries = self._of_analysed_teams(entries)
        for side in self._sides:
            own = [entry for entry in entries if entry.event.team_side == side]
            self._link_goals(own, match.anchors)
            _mark_conflicts(own)
        return entries

    def _of_analysed_teams(self, entries: Sequence[DraftEntry]) -> list[DraftEntry]:
        """Leave out the events of a team that is not analysed, and all references to them."""
        own = [entry for entry in entries if entry.event.team_side in self._sides]
        ids = {entry.event.id for entry in own}
        for entry in own:
            if entry.event.mirrored_event_id not in ids:
                entry.event.mirrored_event_id = None
        return own

    # ------------------------------------------------------------- protocol

    def _from_row(
        self, placed: PlacedRow, hidden: dict[int, float], warnings: list[str]
    ) -> list[DraftEntry]:
        """Return the event of a row, and the one of the other team for the same action."""
        row, color = placed.row, placed.cap_color
        definition = self._catalog.get(row.mapped_event_definition_id)
        if color is None or definition is None:
            missing = "team" if color is None else "event definition"
            warnings.append(f"Left out protocol row {row.row_index + 1}: it has no {missing}.")
            return []
        moment = self._moment(
            row.period_number,
            placed.video_time_sec,
            hidden.get(row.row_index),
            row.normalized_match_time_sec,
        )
        side = self._colors.side_of(color)
        view = TeamView(side=side, definition=definition, is_acting=True, bbox=placed.bbox)
        deed = self._deed(
            definition.event_definition_id, placed.place, is_penalty_throw=placed.is_penalty_throw
        )
        reasons = _row_reasons(placed)
        entries = [
            self._entry(
                view,
                moment,
                self._row_evidence(placed, reasons),
                deed,
                source=SOURCE_PROTOCOL,
                protocol_row_index=row.row_index,
                action_code=row.action_code,
            )
        ]
        if row.action_code == ProtocolActionCode.GOAL:
            entries += self._conceded(row, side, moment, reasons, deed)
        elif row.action_code in _EARNED_FOULS:
            entries += self._earned(placed, side, moment, reasons, deed)
        elif placed.event is not None:
            event = placed.event
            seen = PhysicalEvent(event.action, color, event.candidate, event.secondary_bbox)
            entries += self._mirrored(seen, moment, reasons, deed)
        return _linked(entries)

    def _row_evidence(self, placed: PlacedRow, reasons: list[str]) -> dict[str, Any]:
        row, event = placed.row, placed.event
        is_unresolved = not row.is_team_event and row.match_lineup_id is None
        extra = [StudioReviewReason.PROTOCOL_PLAYER_UNRESOLVED.value] if is_unresolved else []
        return {
            "event_review_reasons": [*reasons, *extra],
            "protocol_lineup_id": row.match_lineup_id,
            "actor_time_sec": _box_time(event, placed.video_time_sec),
        }

    def _conceded(
        self,
        row: ParsedProtocolEvent,
        scorer: TeamSide,
        moment: _Moment,
        reasons: list[str],
        goal: _Deed,
    ) -> list[DraftEntry]:
        """Return the goal as the other team sees it."""
        definition = self._catalog.get(wp.GOAL_CONCEDED)
        if definition is None:
            return []
        view = TeamView(side=_opponent_of(scorer), definition=definition, is_acting=False)
        return [
            self._entry(
                view,
                moment,
                {"event_review_reasons": list(reasons)},
                goal,
                source=SOURCE_PROTOCOL_MIRRORED,
                protocol_row_index=row.row_index,
                action_code=row.action_code,
            )
        ]

    def _earned(
        self,
        placed: PlacedRow,
        offender: TeamSide,
        moment: _Moment,
        reasons: list[str],
        foul: _Deed,
    ) -> list[DraftEntry]:
        """Return the foul as the other team sees it, always for the reviewer to confirm.

        The protocol does not tell who was fouled, or whether anybody was: a technical foul has no
        such player. So the event does not belong to the row, and deleting it leaves the row alone.
        Without a video nobody could find the player, so there is no event either.
        """
        definition = self._catalog.get(_EARNED_FOULS[placed.row.action_code])
        if definition is None or moment.video_time_sec is None:
            return []
        event = placed.event
        bbox = None if event is None else event.secondary_bbox
        view = TeamView(_opponent_of(offender), definition, is_acting=False, bbox=bbox)
        assumed = [] if bbox is not None else [StudioReviewReason.PROTOCOL_EARNED_FOUL_DEFAULT]
        evidence: dict[str, Any] = {
            "event_needs_review": True,
            "event_review_reasons": [*reasons, *(reason.value for reason in assumed)],
            "actor_time_sec": _box_time(event, moment.video_time_sec),
        }
        confidence: dict[str, Any] = {}
        if event is not None:
            evidence |= self._sides_of(event, view)
            confidence["event_confidence"] = event.candidate.confidence
        return [self._entry(view, moment, evidence, foul, source=SOURCE_VISUAL, **confidence)]

    def _mirrored(
        self, event: PhysicalEvent, moment: _Moment, reasons: list[str], deed: _Deed
    ) -> list[DraftEntry]:
        """Return what the video adds to a row, such as who saved the penalty.

        It happened at the clean time of the row, so it shares its lock.
        """
        views = project_action(event, self._colors, self._catalog)
        box_time = {"actor_time_sec": _box_time(event, moment.video_time_sec)}
        return [
            self._entry(
                view,
                moment,
                {"event_review_reasons": list(reasons)} | box_time | self._sides_of(event, view),
                deed,
                source=SOURCE_VISUAL,
                event_confidence=event.candidate.confidence,
            )
            for view in views
            if not view.is_acting
        ]

    # ------------------------------------------------------------- video

    def _from_video(self, event: PhysicalEvent, warnings: list[str]) -> list[DraftEntry]:
        if event.acting_color is None:
            warnings.append(f"Left out {event.describe()}.")
            return []
        candidate = event.candidate
        deed = self._deed(ACTION_RULES[event.action].acting, event.place)
        moment = self._moment(candidate.period_number, candidate.video_time_sec)
        reasons = list(candidate.review_reasons)
        if event.team_doubt is not None:
            reasons.append(event.team_doubt.value)
        doubts = {
            "event_needs_review": candidate.needs_review or bool(reasons),
            "event_review_reasons": reasons,
        }
        return _linked(
            [
                self._entry(
                    view,
                    moment,
                    doubts
                    | self._sides_of(event, view)
                    | {"hinted_lineup_ids": event.hinted_lineup_ids if view.is_acting else []},
                    deed,
                    source=SOURCE_VISUAL,
                    event_confidence=candidate.confidence,
                )
                for view in project_action(event, self._colors, self._catalog)
            ]
        )

    def _sides_of(self, event: PhysicalEvent, view: TeamView) -> dict[str, Any]:
        """Return the goals from the view of one team; Pass 1 tells them from the white one's."""
        candidate = event.candidate
        attacked = candidate.effective_attack_direction()
        defended = candidate.orientation_defended_side
        if self._colors.color_of(view.side) != WHITE:
            attacked = opposite_side(attacked) if attacked != "unknown" else attacked
            defended = opposite_side(defended) if defended is not None else None
        return {
            "goal_side": candidate.goal_side,
            "attack_direction": attacked,
            "defended_side": defended,
        }

    # ------------------------------------------------------------- events

    def _moment(
        self,
        period_number: int,
        video_time_sec: float | None,
        hidden_sec: float | None = None,
        clean_sec: int | None = None,
    ) -> _Moment:
        # What the camera missed before the first recording lies before the start of the video.
        time_sec = hidden_sec if video_time_sec is None else video_time_sec
        timestamp = self._video_start_utc + timedelta(seconds=time_sec or 0.0)
        return _Moment(period_number, video_time_sec, timestamp, clean_sec)

    def _deed(
        self, definition_id: EventDefinitionId, seen: EventPlace, *, is_penalty_throw: bool = False
    ) -> _Deed:
        place = self._placer.acting(definition_id, seen, is_penalty_throw=is_penalty_throw)
        return _Deed(definition_id, place)

    def _place_for(self, view: TeamView, deed: _Deed) -> EventPlace:
        """Return the place of an action from the view of one team."""
        if view.is_acting:
            return deed.place
        other_id = view.definition.event_definition_id
        return self._placer.reacting(deed.definition_id, other_id, deed.place)

    def _entry(
        self,
        view: TeamView,
        moment: _Moment,
        evidence: dict[str, Any],
        deed: _Deed,
        **values: Any,
    ) -> DraftEntry:
        definition = view.definition
        event = StudioDraftEvent(
            **(
                {
                    "id": uuid4(),
                    "event_definition_id": definition.event_definition_id,
                    "prompt_code": definition.prompt_code,
                    "event_name": definition.name,
                    "is_positive": definition.is_positive,
                    "is_shot": definition.is_shot,
                    "is_team_event": definition.is_team_event,
                    "period_number": moment.period_number,
                    "video_time_sec": moment.video_time_sec,
                    "event_timestamp": moment.timestamp,
                    "normalized_match_time_sec": moment.clean_sec,
                    "is_normalized_time_locked": moment.clean_sec is not None,
                    "actor_bbox_normalized": view.bbox,
                    # The protocol leaves no doubt that the event happened.
                    "event_confidence": 1.0,
                    "team_side": view.side,
                    "team_id": self._team_ids[view.side],
                    "cap_color": self._colors.color_of(view.side),
                }
                | coordinates_of(definition, self._place_for(view, deed))
                | values
            )
        )
        needs_review = bool(evidence["event_review_reasons"])
        return DraftEntry(
            event,
            StudioEventEvidence(
                **(
                    {
                        "event_id": event.id,
                        "event_needs_review": needs_review,
                        "has_spatial_hint": view.bbox is not None,
                    }
                    | evidence
                )
            ),
        )

    def _link_goals(
        self, entries: Sequence[DraftEntry], anchors: Sequence[Pass1AnchorCandidate]
    ) -> None:
        """Mark the action that led to each goal of one team.

        An estimated time is not good enough to tell what happened right before a goal.
        """
        shown = [
            entry
            for entry in entries
            if entry.event.video_time_sec is not None
            and StudioReviewReason.PROTOCOL_TIME_INTERPOLATED
            not in entry.evidence.event_review_reasons
        ]
        result = link_goals(
            [candidate_of(entry, self._catalog) for entry in shown],
            anchors,
            GoalLinkRules.for_profile(self._profile),
        )
        for link in result.links:
            cause = shown[link.cause_index].event
            cause.is_lead_to_goal = True
            cause.leads_to_event_id = shown[link.goal_index].event.id


def _opponent_of(side: TeamSide) -> TeamSide:
    return GUEST if side == HOME else HOME


def _box_time(event: PhysicalEvent | None, event_sec: float | None) -> float | None:
    """Return when the boxes of an action were seen, if its event has another time.

    A penalty foul counts from its whistle, but the players were seen at the foul.
    """
    seen_sec = event.candidate.video_time_sec if event is not None else None
    return seen_sec if seen_sec != event_sec else None


def _row_reasons(placed: PlacedRow) -> list[str]:
    """Return the doubts about a row that concern both teams."""
    reasons = []
    if placed.placement in _PLACEMENT_REASONS:
        reasons.append(_PLACEMENT_REASONS[placed.placement])
    if placed.row.normalized_match_time_sec is None:
        reasons.append(StudioReviewReason.PROTOCOL_CLOCK_UNREADABLE)
    if placed.row.needs_review:
        reasons.append(StudioReviewReason.PROTOCOL_ROW_NEEDS_REVIEW)
    return [reason.value for reason in reasons]


def _linked(entries: list[DraftEntry]) -> list[DraftEntry]:
    """Let the two events of one action refer to each other."""
    if len(entries) == 2:
        first, second = entries
        first.event.mirrored_event_id = second.event.id
        second.event.mirrored_event_id = first.event.id
    return entries


def _mark_conflicts(entries: Sequence[DraftEntry]) -> None:
    """Note the events of one team that are too close to tell their players apart.

    A foul that is only assumed to be earned shows no player who could be mistaken for another.
    """
    shown = [
        entry
        for entry in entries
        if entry.event.video_time_sec is not None
        and StudioReviewReason.PROTOCOL_EARNED_FOUL_DEFAULT
        not in entry.evidence.event_review_reasons
    ]
    times = [entry.event.video_time_sec or 0.0 for entry in shown]
    for index in conflicting_event_indices(times):
        shown[index].evidence.conflicting_event_nearby = True
