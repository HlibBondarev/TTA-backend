"""``ASSIST_SAME_AS_SCORER``: an assist never resolves to the scorer of its linked goal (#207).

The goal linker credits an ``Assist`` (and any other cause in the profile's
``scorer_distinct_event_ids``) to the goal it leads to, but each event's actor is matched on its
own Pass 2 window. When both resolve to the same player, the assist's pick is the scorer: the
assist falls back to its runner-up eligible tracked tracklet and stays in review.

The scorer is the goal's own pick. When Pass 2 resolved no tracklet for the goal, it is the
#183 refined pick of the goal's per-frame evidence (the ball carrier at the release), which the
pipeline collects for every goal linked to such a cause; no pick changes because of it.

"Same player" means the same confidently resolved cap. When a cap is unresolved (no OCR, or a
reading below the confidence threshold), it means the same box on the video frames both windows
share: each window runs the same detector on the same frames, so one player gives near-identical
boxes in both.

The decision functions are pure. :func:`live_identity` and :func:`ranked_actors` adapt a live
:class:`~video_analyzer.pass2.actor_matcher.ActorMatchResult`; the offline replay builds the same
inputs from the persisted Pass 2 debug records.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from video_analyzer.pass1.goal_linker import goal_of_cause
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.actor_matcher import ActorMatchResult
from video_analyzer.pass2.cap_resolver import CapResolutionResult
from video_analyzer.pass2.refined_matching import FrameEvidence, TrackEvidence, refine_match
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pass2.tracker import BBox, Tracklet, _bbox_iou
from video_analyzer.sport.profile import Pass2GuardrailSpec, SportProfile

TimedBox = tuple[float, BBox]
"""A tracklet box and the video time of its frame."""

FALLBACK_TEAM_CLASSES: frozenset[TeamClass] = frozenset({TeamClass.TRACKED, TeamClass.GOALKEEPER})
"""Team classes a runner-up must have: a verified tracked-team player."""

_SCORE_DIGITS = 4


class SamePlayerBasis(StrEnum):
    """What decided whether two picks are the same player."""

    CAP = "CAP"
    BOX = "BOX"
    NO_EVIDENCE = "NO_EVIDENCE"
    """Neither both caps nor enough shared frames: the picks are not judged the same."""


@dataclass(frozen=True, slots=True)
class ActorIdentity:
    """The actor an event resolved to: its tracklet boxes and confidently read cap."""

    track_id: int | None
    boxes: tuple[TimedBox, ...] = ()
    cap_number: int | None = None


@dataclass(frozen=True, slots=True)
class RankedActor:
    """One scored tracklet of an event's actor ranking."""

    track_id: int
    score: float
    team_class: TeamClass


@dataclass(frozen=True, slots=True)
class SamePlayerCheck:
    """Whether two picks are one player, and the evidence behind the verdict."""

    basis: SamePlayerBasis
    same: bool
    shared_frames: int = 0
    matching_frames: int = 0


@dataclass(frozen=True, slots=True)
class AssistScorerDecision:
    """The guardrail's verdict for one scorer-distinct cause and its linked goal."""

    goal_event_index: int
    """1-based Pass 2 index of the linked goal."""
    check: SamePlayerCheck
    original_track_id: int | None
    fallback: RankedActor | None = None
    """Runner-up eligible tracked tracklet; set only when the cause resolved to the scorer."""
    scorer_caps: frozenset[int] = frozenset()
    """Caps known to be the scorer's; they are dropped from the cause's candidates."""

    @property
    def flagged(self) -> bool:
        """The cause resolved to the scorer and goes to review with ``ASSIST_SAME_AS_SCORER``."""
        return self.check.same

    @property
    def final_track_id(self) -> int | None:
        """The cause's actor tracklet after the guardrail (the runner-up when flagged)."""
        if not self.flagged:
            return self.original_track_id
        return self.fallback.track_id if self.fallback is not None else None

    def to_debug_dict(self) -> dict[str, Any]:
        """JSON-serializable decision for the Pass 2 debug record."""
        fallback = self.fallback
        return {
            "goalEventIndex": self.goal_event_index,
            "basis": str(self.check.basis),
            "samePlayer": self.check.same,
            "sharedFrames": self.check.shared_frames,
            "matchingFrames": self.check.matching_frames,
            "originalTrackId": self.original_track_id,
            "fallbackTrackId": fallback.track_id if fallback is not None else None,
            "fallbackScore": round(fallback.score, _SCORE_DIGITS) if fallback else None,
            "scorerCaps": sorted(self.scorer_caps),
        }


def scorer_distinct_pairs(
    events: Sequence[Pass1EventCandidate],
    cause_indices: Iterable[int],
    profile: SportProfile,
) -> list[tuple[int, int]]:
    """``(cause, goal)`` index pairs (0-based) of every linked scorer-distinct cause."""
    distinct = profile.scorer_distinct_event_ids
    pairs: list[tuple[int, int]] = []
    for cause in sorted(cause_indices):
        if events[cause].definition.event_definition_id not in distinct:
            continue
        goal = goal_of_cause(events, cause, profile.goal_event_ids)
        if goal is not None:
            pairs.append((cause, goal))
    return pairs


def decide_assist(
    assist: ActorIdentity,
    goal: ActorIdentity,
    ranked: Sequence[RankedActor],
    boxes_by_track: Mapping[int, Sequence[TimedBox]],
    goal_event_index: int,
    spec: Pass2GuardrailSpec,
) -> AssistScorerDecision:
    """Decide whether the assist resolved to the scorer and, if so, its runner-up.

    Args:
        assist: The assist's pick.
        goal: The linked goal's pick (the scorer).
        ranked: The assist's scored tracklets.
        boxes_by_track: Boxes of every tracklet of the assist's window.
        goal_event_index: 1-based index of the goal, for the debug record.
        spec: Guardrail thresholds of the sport profile.
    """
    check = same_player(assist, goal, spec)
    if not check.same:
        return AssistScorerDecision(goal_event_index, check, assist.track_id)
    fallback = runner_up(ranked, assist.track_id, goal, boxes_by_track, spec)
    caps = frozenset(cap for cap in (assist.cap_number, goal.cap_number) if cap is not None)
    return AssistScorerDecision(goal_event_index, check, assist.track_id, fallback, caps)


def same_player(
    first: ActorIdentity, second: ActorIdentity, spec: Pass2GuardrailSpec
) -> SamePlayerCheck:
    """Whether two picks are one player: by cap when both are read, else by shared boxes."""
    if first.cap_number is not None and second.cap_number is not None:
        return SamePlayerCheck(SamePlayerBasis.CAP, first.cap_number == second.cap_number)
    shared, matching = box_agreement(first.boxes, second.boxes, spec)
    if shared < spec.same_box_min_shared_frames:
        return SamePlayerCheck(SamePlayerBasis.NO_EVIDENCE, False, shared, matching)
    same = matching >= spec.same_box_min_match_share * shared
    return SamePlayerCheck(SamePlayerBasis.BOX, same, shared, matching)


def box_agreement(
    first: Sequence[TimedBox], second: Sequence[TimedBox], spec: Pass2GuardrailSpec
) -> tuple[int, int]:
    """``(shared, matching)``: frames both tracklets are on, and those whose boxes overlap."""
    shared = matching = 0
    for time_sec, box in first:
        other = _box_at(second, time_sec, spec.shared_frame_tolerance_sec)
        if other is None:
            continue
        shared += 1
        matching += int(_bbox_iou(box, other) >= spec.same_box_min_iou)
    return shared, matching


def runner_up(
    ranked: Sequence[RankedActor],
    original_track_id: int | None,
    scorer: ActorIdentity,
    boxes_by_track: Mapping[int, Sequence[TimedBox]],
    spec: Pass2GuardrailSpec,
) -> RankedActor | None:
    """Best eligible tracked tracklet other than the pick and the scorer.

    A tracklet whose boxes are the scorer's (a second fragment of the same player) is never a
    runner-up. Equal scores go to the lower track id, so the choice never depends on order.
    """
    scorer_boxes = ActorIdentity(scorer.track_id, scorer.boxes)
    eligible = [
        actor
        for actor in ranked
        if actor.track_id != original_track_id
        and actor.team_class in FALLBACK_TEAM_CLASSES
        and not same_player(
            ActorIdentity(actor.track_id, tuple(boxes_by_track.get(actor.track_id, ()))),
            scorer_boxes,
            spec,
        ).same
    ]
    return min(eligible, key=lambda actor: (-actor.score, actor.track_id), default=None)


def confident_cap(cap_result: CapResolutionResult | None, min_confidence: float) -> int | None:
    """The cap reading when it reaches ``min_confidence``, else ``None`` (unresolved)."""
    if cap_result is None or cap_result.confidence < min_confidence:
        return None
    return cap_result.resolved_cap_number


def live_identity(
    result: ActorMatchResult | None, cap_result: CapResolutionResult | None, min_confidence: float
) -> ActorIdentity:
    """The actor of a live Pass 2 event: its final pick and its confident cap reading."""
    matched = result.matched if result is not None else None
    if matched is None:
        return ActorIdentity(None, (), confident_cap(cap_result, min_confidence))
    tracklet = matched.tracklet
    return ActorIdentity(
        tracklet.track_id, tracklet_boxes(tracklet), confident_cap(cap_result, min_confidence)
    )


def scorer_identity(
    result: ActorMatchResult | None, cap_result: CapResolutionResult | None, min_confidence: float
) -> ActorIdentity:
    """The goal's actor: its own pick, else the refined pick of its per-frame evidence."""
    identity = live_identity(result, cap_result, min_confidence)
    if identity.track_id is not None or result is None or result.frame_evidence is None:
        return identity
    return carrier_identity(result.frame_evidence, identity.cap_number) or identity


def carrier_identity(evidence: FrameEvidence, cap_number: int | None) -> ActorIdentity | None:
    """The #183 refined pick of ``evidence`` as an identity, when it held or released the ball.

    ``None`` when refinement makes no pick or picks a player on spatial evidence alone: such a
    pick may be the passer, and the scorer then stays unknown.
    """
    accepted = refine_match(evidence).accepted
    if accepted is None or max(accepted.possession, accepted.origin) <= 0.0:
        return None
    track = next(track for track in evidence.tracks if track.track_id == accepted.track_id)
    return ActorIdentity(accepted.track_id, track_evidence_boxes(track), cap_number)


def tracklet_boxes(tracklet: Tracklet) -> tuple[TimedBox, ...]:
    return tuple((obs.video_time_sec, obs.bbox_xyxy) for obs in tracklet.observations)


def track_evidence_boxes(track: TrackEvidence) -> tuple[TimedBox, ...]:
    return tuple((sample.video_time_sec, sample.bbox) for sample in track.samples)


def ranked_actors(result: ActorMatchResult | None) -> tuple[RankedActor, ...]:
    """The ranking the final pick came from: the refined one when it replaced the pick."""
    if result is None:
        return ()
    refined = result.refined
    if refined is not None and refined.accepted is not None:
        evidence = result.frame_evidence
        teams = {track.track_id: track.team_class for track in evidence.tracks} if evidence else {}
        return tuple(
            RankedActor(c.track_id, c.score, teams.get(c.track_id, TeamClass.UNKNOWN))
            for c in refined.candidates
        )
    return tuple(
        RankedActor(b.track_id, b.final_score, b.team_evidence.team_class)
        for b in result.breakdowns
        if b.final_score is not None
    )


def _box_at(boxes: Sequence[TimedBox], time_sec: float, tolerance_sec: float) -> BBox | None:
    """The box nearest ``time_sec`` within ``tolerance_sec``, or ``None``."""
    nearest = min(boxes, key=lambda item: abs(item[0] - time_sec), default=None)
    if nearest is None or abs(nearest[0] - time_sec) > tolerance_sec:
        return None
    return nearest[1]
