"""Offline replay of the deterministic ``isLeadToGoal`` linker (no API calls).

Two replays share :func:`link_goals` with the pipeline:

* :func:`replay_draft_goal_links` re-derives every flag of a draft (whose periods are already
  chronological, e.g. after ``replay-periods`` and ``replay-anchors``) and returns the relinked
  draft copy, ready for the ``evaluate`` command.
* :func:`replay_truth_goal_links` runs the linker on the coach-verified events and anchors of a
  full-match ground truth and scores it against the labelled ``isLeadToGoal`` events.
"""

from __future__ import annotations

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from video_analyzer.eval.full_match import Ratio
from video_analyzer.eval.period_replay import (
    draft_anchor_candidates,
    draft_event_candidate,
    validate_draft,
)
from video_analyzer.eval.schema import FullMatchGroundTruth, GroundTruthEvent
from video_analyzer.pass1.goal_linker import GoalLinkResult, GoalLinkRules, link_goals
from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.schemas.draft import FoulImpact, TimeAnchorType
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile

if TYPE_CHECKING:
    # Type-only: importing the debug package first would close a debug <-> verifier cycle.
    from video_analyzer.debug.models import VerdictsArtifact

_LEAD_TO_GOAL_KEY = "isLeadToGoal"
_TIME_DECIMALS = 3
# ``VerdictStatus.VERDICT`` and ``VerdictKind.KEEP`` (string enums) of the verifier.
_VERDICT_STATUS = "verdict"
_KEEP_VERDICT = "keep"


@dataclass(frozen=True, slots=True)
class ReplayedLink:
    """One linked cause and its goal."""

    cause_sec: float
    cause_name: str
    goal_sec: float
    goal_name: str
    cause_class: str | None
    active_sec: float | None

    def render(self) -> str:
        active = f"{self.active_sec:.1f}s active" if self.active_sec is not None else "n/a"
        return (
            f"{self.cause_name} {self.cause_sec:.1f} -> {self.goal_name} {self.goal_sec:.1f} "
            f"({active}, {self.cause_class})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "causeSec": self.cause_sec,
            "causeName": self.cause_name,
            "goalSec": self.goal_sec,
            "goalName": self.goal_name,
            "causeClass": self.cause_class,
            "activeSec": self.active_sec,
        }


@dataclass(slots=True)
class DraftGoalLinkReplay:
    """Relinked draft plus flag counts before and after the replay."""

    draft: dict[str, Any]
    flagged_before: int
    flagged_on_goals_before: int
    links: list[ReplayedLink] = field(default_factory=list)
    flagged_on_goals_after: int = 0

    @property
    def flagged_after(self) -> int:
        return len(self.links)

    def to_dict(self) -> dict[str, Any]:
        return {
            "flaggedBefore": self.flagged_before,
            "flaggedOnGoalsBefore": self.flagged_on_goals_before,
            "flaggedAfter": self.flagged_after,
            "flaggedOnGoalsAfter": self.flagged_on_goals_after,
            "links": [link.to_dict() for link in self.links],
        }


@dataclass(slots=True)
class TruthGoalLinkReplay:
    """Linker output on the ground truth, scored against its labelled causes."""

    links: list[ReplayedLink]
    precision: Ratio
    recall: Ratio
    missed_causes: list[tuple[float, str]] = field(default_factory=list)
    unknown_polarity: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "precision": self.precision.value,
            "recall": self.recall.value,
            "linked": self.precision.denominator,
            "correct": self.precision.numerator,
            "labeled": self.recall.denominator,
            "unknownPolarity": self.unknown_polarity,
            "links": [link.to_dict() for link in self.links],
            "missedCauses": [
                {"causeSec": sec, "causeName": name} for sec, name in self.missed_causes
            ],
        }


def replay_draft_goal_links(
    draft: dict[str, Any],
    profile: SportProfile,
    verdicts: VerdictsArtifact | None = None,
) -> DraftGoalLinkReplay:
    """Re-derive every ``isLeadToGoal`` flag of a copy of ``draft`` (left unchanged).

    The draft does not record whether a ``StoppageStart`` was verified, and the pipeline drops
    an unverified trailing start from the goal-link stoppages. A start therefore counts as
    verified only when ``verdicts`` (the run's ``verifier/verdicts.json``) holds a surviving
    ``keep`` verdict for it; without verdicts every start is treated as unverified, as the
    pipeline does when the verifier is disabled or fails open. Paired stoppages are unaffected.

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    items: list[dict[str, Any]] = replayed.get("events", [])
    events = [draft_event_candidate(item) for item in items]
    goal_ids = profile.goal_event_ids
    replay = DraftGoalLinkReplay(
        draft=replayed,
        flagged_before=sum(1 for item in items if item.get(_LEAD_TO_GOAL_KEY)),
        flagged_on_goals_before=_flags_on_goals(items, events, goal_ids),
    )
    anchors = draft_anchor_candidates(replayed)
    verified = _verified_stoppage_starts(verdicts)
    for anchor in anchors:
        if anchor.type == TimeAnchorType.STOPPAGE_START:
            anchor.verified = round(anchor.video_time_sec, _TIME_DECIMALS) in verified
    result = link_goals(events, anchors, GoalLinkRules.for_profile(profile))
    causes = result.cause_indices()
    for index, item in enumerate(items):
        item[_LEAD_TO_GOAL_KEY] = index in causes
    replay.links = _replayed_links(events, result)
    replay.flagged_on_goals_after = _flags_on_goals(items, events, goal_ids)
    return replay


def replay_truth_goal_links(
    truth: FullMatchGroundTruth, profile: SportProfile
) -> TruthGoalLinkReplay:
    """Link the ground-truth goals from its own events and anchors, then score the links."""
    labels = truth.ground_truth_events
    # Events whose polarity is neither labelled nor known to the profile are left out: a
    # guessed polarity could link a goal to a cause of the wrong sign.
    kept = [
        (index, candidate)
        for index, label in enumerate(labels)
        if (candidate := _truth_event_candidate(label, profile)) is not None
    ]
    label_index = [index for index, _ in kept]
    events = [candidate for _, candidate in kept]
    anchors = [
        Pass1AnchorCandidate(
            video_time_sec=anchor.video_time_sec,
            period_number=anchor.period_number or 1,
            type=TimeAnchorType(anchor.type),
            confidence=1.0,
            verified=True,
        )
        for anchor in truth.ground_truth_time_anchors
    ]
    result = link_goals(events, anchors, GoalLinkRules.for_profile(profile))
    causes = {label_index[position] for position in result.cause_indices()}
    labeled = {index for index, label in enumerate(labels) if label.is_lead_to_goal}
    return TruthGoalLinkReplay(
        links=_replayed_links(events, result),
        precision=Ratio.of(len(causes & labeled), len(causes)),
        recall=Ratio.of(len(causes & labeled), len(labeled)),
        missed_causes=[
            (labels[i].video_time_sec, _label_name(labels[i])) for i in sorted(labeled - causes)
        ],
        unknown_polarity=len(labels) - len(events),
    )


def _truth_event_candidate(
    label: GroundTruthEvent, profile: SportProfile
) -> Pass1EventCandidate | None:
    is_positive = label.is_positive
    if is_positive is None:
        is_positive = profile.event_polarity(EventDefinitionId(label.event_definition_id))
    if is_positive is None:
        return None
    name = _label_name(label)
    definition = EventDefinition(
        prompt_code=name,
        event_definition_id=label.event_definition_id,
        name=name,
        short_name=name,
        is_positive=is_positive,
        is_shot=False,
        score=0,
        foul_impact=FoulImpact.NONE,
        penalty_duration_seconds=None,
    )
    return Pass1EventCandidate(
        video_time_sec=label.video_time_sec,
        definition=definition,
        period_number=label.period_number or 1,
        actor_bbox_normalized=None,
        pool_zone_hint=None,
        cap_color_hint=None,
        confidence=1.0,
    )


def _replayed_links(
    events: Sequence[Pass1EventCandidate], result: GoalLinkResult
) -> list[ReplayedLink]:
    return [
        ReplayedLink(
            cause_sec=events[link.cause_index].video_time_sec,
            cause_name=_name(events[link.cause_index]),
            goal_sec=events[link.goal_index].video_time_sec,
            goal_name=_name(events[link.goal_index]),
            cause_class=link.cause_class,
            active_sec=link.active_sec,
        )
        for link in result.links
        if link.cause_index is not None
    ]


def _flags_on_goals(
    items: Sequence[dict[str, Any]],
    events: Sequence[Pass1EventCandidate],
    goal_ids: frozenset[EventDefinitionId],
) -> int:
    return sum(
        1
        for item, event in zip(items, events, strict=True)
        if item.get(_LEAD_TO_GOAL_KEY) and event.definition.event_definition_id in goal_ids
    )


def _verified_stoppage_starts(verdicts: VerdictsArtifact | None) -> frozenset[float]:
    """Times of the ``StoppageStart`` anchors the verifier kept with an explicit ``keep``."""
    if verdicts is None:
        return frozenset()
    return frozenset(
        round(record.video_time_sec, _TIME_DECIMALS)
        for record in verdicts.verdicts
        if record.item_kind == "anchor"
        and record.label == TimeAnchorType.STOPPAGE_START.value
        and record.status == _VERDICT_STATUS
        and record.verdict == _KEEP_VERDICT
        and record.survived
    )


def _label_name(label: GroundTruthEvent) -> str:
    return label.short_name or str(label.event_definition_id)


def _name(event: Pass1EventCandidate) -> str:
    return event.definition.short_name
