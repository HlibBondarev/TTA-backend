"""One neutral timeline of the match, merged from the answers for the overlapping chunks."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from video_analyzer.media.ffmpeg_client import VideoChunk
from video_analyzer.pass1.anchor_reconciler import AnchorReconciler
from video_analyzer.pass1.bbox import normalize_bbox
from video_analyzer.pass1.chunk_time import ChunkResult, resolve_chunk_offsets
from video_analyzer.pass1.deduplicator import (
    DeduplicationResult,
    EventDeduplicator,
    MergeProvenance,
)
from video_analyzer.pass1.models import (
    ATTACK_DIRECTION_UNKNOWN,
    Pass1AnchorCandidate,
    Pass1ChunkResult,
    Pass1EventCandidate,
    Pass1RawAnchor,
    Pass1RawEvent,
)
from video_analyzer.pass1.period_segmenter import PERIOD_BOUNDARY_INFERRED, PeriodRules
from video_analyzer.pass1.period_start_resolver import PERIOD_START_FIRST_TOUCH
from video_analyzer.pass1.stoppage_pruning import (
    prune_orphan_stoppage_ends,
    prune_superseded_stoppage_starts,
)
from video_analyzer.pipeline.orientation import MatchOrientation, annotate_events
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.dual_vision import (
    COLOR_UNKNOWN,
    PhysicalChunkResult,
    PhysicalObservation,
)
from video_analyzer.studio.goal_stoppages import GoalStoppageRecovery, SeenPlay
from video_analyzer.studio.match_clock import MatchPeriods, PeriodSpan
from video_analyzer.studio.physical_actions import (
    DEAD_TIME_ACTIONS,
    GOAL_ACTIONS,
    GOAL_REPORT_ACTIONS,
    ONE_TEAM_ACTIONS,
    PhysicalAction,
    PhysicalEvent,
)
from video_analyzer.studio.protocol_models import BLUE, WHITE, CapColor
from video_analyzer.studio.spatial_coords import EventPlace, first_known, seen_place
from video_analyzer.verifier.duplicate_suppression import EventPairCheck, suppress_duplicates

ChunkAnswer = tuple[VideoChunk, PhysicalChunkResult]

_PLACEHOLDER_PERIOD = 1
_INFERRED_CONFIDENCE = 0.5
_MILLISECONDS = 1000.0
_BOUNDARY_TYPES = frozenset({TimeAnchorType.PERIOD_START, TimeAnchorType.PERIOD_END})
_STOPPAGE_TYPES = frozenset({TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END})


@dataclass(slots=True)
class MergedAnswers:
    """The answers of all chunks on the time axis of the review video."""

    results: list[ChunkResult]
    merged: DeduplicationResult
    # Boxes of the second players, in the order of the merged candidates.
    secondary_boxes: list[list[float] | None]
    # Where the actions happened, in the same order.
    places: list[EventPlace]
    anchors: list[Pass1AnchorCandidate]
    warnings: list[str] = field(default_factory=list)


def merge_answers(
    answers: Sequence[ChunkAnswer],
    actions: Sequence[EventDefinition],
    periods: MatchPeriods,
    min_confidence: float,
    profile: SportProfile,
) -> MergedAnswers:
    """Merge what overlapping chunks reported.

    The periods come from the recordings, never from the model.

    Args:
        answers: Answer for every chunk, in chunk order.
        actions: Catalog made by :func:`~.physical_actions.build_action_catalog`.
        periods: Periods that the review video shows.
        min_confidence: Less certain actions are ignored.
        profile: Supplies the stoppage clock rule.
    """
    results, warnings = resolve_chunk_offsets(
        [(chunk, _to_pass1(chunk, answer, periods)) for chunk, answer in answers]
    )
    _tell_periods(results, periods)
    duration_sec = periods.spans[-1].end_sec
    merged = EventDeduplicator().process_detailed(results, actions, duration_sec, min_confidence)
    warnings.extend(merged.warnings)
    merger = _AnchorMerger(results, merged.candidates, profile, warnings)
    anchors = [anchor for span in periods.spans for anchor in merger.period(span)]
    observations = {
        (chunk.index, index): observation
        for chunk, answer in answers
        for index, observation in enumerate(answer.physical_events)
    }
    reports = [_reports_of(item, observations) for item in merged.provenance]
    return MergedAnswers(
        results=results,
        merged=merged,
        secondary_boxes=[_secondary_box(items) for items in reports],
        places=[_place_of(items) for items in reports],
        anchors=anchors,
        warnings=warnings,
    )


def _to_pass1(
    chunk: VideoChunk, answer: PhysicalChunkResult, periods: MatchPeriods
) -> Pass1ChunkResult:
    """Express an answer in the models of the single-team Pass 1; "tracked" means white here."""
    direction = answer.white_attack_direction
    if periods.at(chunk.start_sec) != periods.at(math.nextafter(chunk.end_sec, 0.0)):
        # The teams may have changed ends inside the clip.
        direction = ATTACK_DIRECTION_UNKNOWN
    return Pass1ChunkResult(
        tracked_attack_direction=direction,
        period_events=[_to_raw_event(item) for item in answer.physical_events],
        time_anchors=[
            Pass1RawAnchor(period_number=_PLACEHOLDER_PERIOD, **item.model_dump())
            for item in answer.time_anchors
        ],
    )


def _tell_periods(results: Iterable[ChunkResult], periods: MatchPeriods) -> None:
    """Give everything that the chunks report the period that the video shows at that time."""
    for chunk, result in results:
        for item in (*result.period_events, *result.time_anchors):
            item.period_number = periods.at(chunk.start_sec + item.time_sec).period_number


def _to_raw_event(item: PhysicalObservation) -> Pass1RawEvent:
    return Pass1RawEvent(
        time_sec=item.time_sec,
        prompt_code=item.action,
        period_number=_PLACEHOLDER_PERIOD,
        actor_bbox_normalized=item.actor_bbox_normalized,
        goal_side=item.goal_side,
        cap_color_hint=None if item.acting_cap_color == COLOR_UNKNOWN else item.acting_cap_color,
        confidence=item.confidence,
        evidence=item.evidence,
    )


def _reports_of(
    provenance: MergeProvenance, observations: dict[tuple[int, int], PhysicalObservation]
) -> list[PhysicalObservation]:
    """Return the observations that were merged into one action, the most certain one first."""
    members = sorted(provenance.members, key=lambda member: -member.confidence)
    return [observations[member.key.chunk_index, member.key.event_index] for member in members]


def _secondary_box(reports: Iterable[PhysicalObservation]) -> list[float] | None:
    """Return the box of the second player from the first observation that has one."""
    boxes = (normalize_bbox(report.secondary_actor_bbox_normalized) for report in reports)
    return next((box for box in boxes if box is not None), None)


def _place_of(reports: Iterable[PhysicalObservation]) -> EventPlace:
    """Return the place of an action from the first observations that tell it."""
    return first_known(
        seen_place(report.location_x, report.location_y, report.shot_target_x, report.shot_target_y)
        for report in reports
    )


# --------------------------------------------------------------------- anchors


class _AnchorMerger:
    """Merges the anchors of overlapping chunks, one recorded period at a time."""

    def __init__(
        self,
        results: Sequence[ChunkResult],
        candidates: Sequence[Pass1EventCandidate],
        profile: SportProfile,
        warnings: list[str],
    ) -> None:
        self._results = results
        self._times_of = _times_by_action(candidates)
        self._rule = profile.stoppage_clock_rule
        self._recovery = GoalStoppageRecovery(profile)
        self._warnings = warnings

    def period(self, span: PeriodSpan) -> list[Pass1AnchorCandidate]:
        """Return exactly one start and one end, and the complete stoppages between them."""
        boundaries, _ = self._merged(span, _BOUNDARY_TYPES, -math.inf, math.inf)
        start = self._boundary(span, boundaries, TimeAnchorType.PERIOD_START)
        end = self._boundary(span, boundaries, TimeAnchorType.PERIOD_END)
        stoppages, unpaired = self._merged(
            span, _STOPPAGE_TYPES, start.video_time_sec, end.video_time_sec
        )
        for prune in (prune_superseded_stoppage_starts, prune_orphan_stoppage_ends):
            stoppages, notes = prune(stoppages)
            self._warnings.extend(notes)
        # Without its end the last one would turn the rest of the period into dead time.
        trailing = stoppages[-1:] if _is_open(stoppages) else []
        stoppages, notes = self._recovery.recover(
            stoppages[: len(stoppages) - len(trailing)],
            [*unpaired, *trailing],
            self._seen_play(start.video_time_sec, end.video_time_sec),
        )
        self._warnings.extend(notes)
        self._warnings.extend(
            f"Removed the StoppageStart at {lost.video_time_sec}s (period {span.period_number}): "
            "no restart was found."
            for lost in trailing
            if not any(lost is stoppage for stoppage in stoppages)
        )
        return [start, *stoppages, end]

    def _seen_play(self, start_sec: float, end_sec: float) -> SeenPlay:
        """Return what tells in a period whether play was stopped for a goal."""

        def times_of(actions: Iterable[PhysicalAction]) -> list[float]:
            times = (t for action in actions for t in self._times_of[action])
            return [t for t in times if start_sec <= t <= end_sec]

        return SeenPlay(
            goals_sec=times_of(GOAL_ACTIONS),
            live_sec=times_of(set(PhysicalAction) - DEAD_TIME_ACTIONS - GOAL_REPORT_ACTIONS),
            end_sec=end_sec,
        )

    def _merged(
        self, span: PeriodSpan, kinds: frozenset[TimeAnchorType], first: float, last: float
    ) -> tuple[list[Pass1AnchorCandidate], list[Pass1AnchorCandidate]]:
        """Merge the anchors of some types strictly between two moments of a period.

        Returns:
            The merged anchors, and the starts of stoppages that were dropped for lack of an end.
        """

        def is_wanted(chunk: VideoChunk, anchor: Pass1RawAnchor) -> bool:
            return (
                anchor.period_number == span.period_number
                and anchor.type in kinds
                and first < chunk.start_sec + anchor.time_sec < last
            )

        merged = AnchorReconciler().reconcile_detailed(
            [
                (
                    chunk,
                    Pass1ChunkResult(
                        time_anchors=[a for a in result.time_anchors if is_wanted(chunk, a)]
                    ),
                )
                for chunk, result in self._results
            ],
            span.end_sec,
            period_rules=PeriodRules(periods_count=1),
            stoppage_clock_rule=self._rule,
            period_label=span.period_number,
        )
        self._warnings.extend(merged.warnings)
        unpaired = merged.orphaned_starts()
        for anchor in (*merged.anchors, *unpaired):
            anchor.period_number = span.period_number
        return sorted(merged.anchors, key=lambda anchor: anchor.video_time_sec), unpaired

    def _boundary(
        self,
        span: PeriodSpan,
        anchors: Sequence[Pass1AnchorCandidate],
        boundary: TimeAnchorType,
    ) -> Pass1AnchorCandidate:
        """Return the start or the end of a period, or the edge of its recording if none was seen.

        A start in the second half of the recording, and an end in the first one, is a restart
        after a stoppage that was mistaken for a boundary of the period.
        """
        is_start = boundary == TimeAnchorType.PERIOD_START
        middle = (span.start_sec + span.end_sec) / 2
        plausible: list[Pass1AnchorCandidate] = []
        for anchor in anchors:
            if anchor.type != boundary:
                continue
            if (anchor.video_time_sec <= middle) == is_start:
                plausible.append(anchor)
                continue
            self._warnings.append(
                f"Ignored a {boundary.value} at {anchor.video_time_sec}s: it lies in the wrong "
                f"half of the recording of period {span.period_number}."
            )
        if plausible:
            return plausible[0 if is_start else -1]
        if not is_start:
            return _inferred(span, boundary, math.floor(span.end_sec * _MILLISECONDS))
        # Recordings often begin long before the swim-off.
        sprints_sec = self._times_of[PhysicalAction.SPRINT_WON]
        sprint_sec = next((t for t in sprints_sec if span.start_sec <= t <= middle), None)
        first_sec = span.start_sec if sprint_sec is None else sprint_sec
        return _inferred(span, boundary, math.ceil(first_sec * _MILLISECONDS))


def _times_by_action(
    candidates: Iterable[Pass1EventCandidate],
) -> dict[PhysicalAction, list[float]]:
    times: dict[PhysicalAction, list[float]] = defaultdict(list)
    for candidate in candidates:
        times[PhysicalAction(candidate.definition.prompt_code)].append(candidate.video_time_sec)
    return times


def _is_open(stoppages: Sequence[Pass1AnchorCandidate]) -> bool:
    """Tell whether the last stoppage has no end."""
    return bool(stoppages) and stoppages[-1].type == TimeAnchorType.STOPPAGE_START


def _inferred(span: PeriodSpan, boundary: TimeAnchorType, time_ms: int) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=time_ms / _MILLISECONDS,
        period_number=span.period_number,
        type=boundary,
        confidence=_INFERRED_CONFIDENCE,
        needs_review=True,
        evidence=f"{PERIOD_BOUNDARY_INFERRED}: not seen in the recording of the period.",
    )


def is_inferred(anchor: Pass1AnchorCandidate) -> bool:
    """Tell whether an anchor only marks the edge of a recording.

    A period start that nobody announced but whose swim-off was seen is a real one.
    """
    evidence = anchor.evidence or ""
    return (
        evidence.startswith(PERIOD_BOUNDARY_INFERRED) and PERIOD_START_FIRST_TOUCH not in evidence
    )


# --------------------------------------------------------------------- events


def build_physical_events(
    answers: MergedAnswers, orientation: MatchOrientation, profile: SportProfile
) -> tuple[list[PhysicalEvent], list[str]]:
    """Give every merged action its team and remove double reports.

    Args:
        answers: Merged answers; their candidates are annotated with the orientation.
        orientation: Goals of the white team.
        profile: Supplies the goal sides of the events and the duplicate rules.

    Returns:
        The actions in time order and one warning per removed report.
    """
    candidates = answers.merged.candidates
    events = [
        PhysicalEvent(
            action=PhysicalAction(candidate.definition.prompt_code),
            acting_color=None,
            candidate=candidate,
            secondary_bbox=box,
            place=place,
        )
        for candidate, box, place in zip(
            candidates, answers.secondary_boxes, answers.places, strict=True
        )
    ]
    tell_teams(events, orientation, profile)
    kept, warnings = _without_duplicates(events, answers, profile)
    return sorted(kept, key=lambda event: event.video_time_sec), warnings


def tell_teams(
    events: Sequence[PhysicalEvent], orientation: MatchOrientation, profile: SportProfile
) -> None:
    """Give every action the reported team, or the one that fits the goal where it happened.

    A model that mistakes the team still sees the right goal: in two recorded runs of a full
    match the goal was right in all 25 reports of real goals, but the team only in 18.

    Args:
        events: Actions, changed in place.
        orientation: Goals of the white team.
        profile: Supplies the goal sides of the events.
    """
    annotate_events([event.candidate for event in events], orientation)
    for event in events:
        at_goal = _color_at_goal(event.candidate, profile)
        event.acting_color = _reported_color(event.candidate) or at_goal
        # What a single chunk says about the direction of play is as doubtful as its teams.
        event.color_at_goal = at_goal if orientation.is_resolved else None


def _reported_color(candidate: Pass1EventCandidate) -> CapColor | None:
    if candidate.cap_color_hint is None:
        return None
    return WHITE if candidate.cap_color_hint == WHITE else BLUE


def _color_at_goal(candidate: Pass1EventCandidate, profile: SportProfile) -> CapColor | None:
    """Return the team that does this at the goal where it was seen, as far as that is known."""
    rule = profile.goal_side_rules.get(candidate.definition.event_definition_id)
    attacked_by_white = candidate.effective_attack_direction()
    if rule is None or candidate.goal_side is None or attacked_by_white == ATTACK_DIRECTION_UNKNOWN:
        return None
    is_at_attacked_goal = candidate.goal_side == attacked_by_white
    return WHITE if is_at_attacked_goal == (rule.expected_goal == "attacked") else BLUE


def _without_duplicates(
    events: Sequence[PhysicalEvent], answers: MergedAnswers, profile: SportProfile
) -> tuple[list[PhysicalEvent], list[str]]:
    """Remove double reports of one action.

    Both teams can foul or steal at almost the same time, but only one of them can shoot, so
    two shots with different caps are one shot whose team is in doubt.
    """
    groups: dict[CapColor | None, list[PhysicalEvent]] = defaultdict(list)
    for event in events:
        groups[None if event.action in ONE_TEAM_ACTIONS else event.acting_color].append(event)
    by_candidate = {id(event.candidate): event for event in events}
    is_split = _split_by_a_break(answers.anchors)
    removed: set[int] = set()
    warnings: list[str] = []
    for group in groups.values():
        result = suppress_duplicates(
            [event.candidate for event in group], answers.merged.conflict_groups, profile, is_split
        )
        warnings.extend(result.warnings)
        for record in result.suppressed:
            removed.add(id(record.removed))
            kept = by_candidate[id(record.kept)]
            if by_candidate[id(record.removed)].acting_color != kept.acting_color:
                kept.is_team_disputed = True
    return [event for event in events if id(event.candidate) not in removed], warnings


def _split_by_a_break(anchors: Iterable[Pass1AnchorCandidate]) -> EventPairCheck:
    """Return a check whether play was seen to stop between two actions of different periods.

    Different periods alone prove nothing: overlapping chunks may report one action on both sides
    of the border.
    """
    breaks_sec = sorted(anchor.video_time_sec for anchor in anchors if not is_inferred(anchor))

    def is_split(first: Pass1EventCandidate, second: Pass1EventCandidate) -> bool:
        if first.period_number == second.period_number:
            return False
        earlier_sec, later_sec = sorted((first.video_time_sec, second.video_time_sec))
        index = bisect_left(breaks_sec, earlier_sec)
        return index < len(breaks_sec) and breaks_sec[index] <= later_sec

    return is_split
