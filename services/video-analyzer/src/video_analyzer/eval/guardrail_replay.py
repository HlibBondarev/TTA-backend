"""Offline replay of the #207 Pass 2 guardrails on a run's draft and Pass 2 debug records.

The replay never calls a model. It rebuilds, from each ``event_NNN_pass2.json`` record, exactly
the inputs the live pipeline gives the guardrails and reports:

* ``SHOT_DIRECTION_INCONSISTENT`` for every shot-class event, from the persisted kept balls and
  the time anchor (recomputed for records written before #205). With a full-match ground truth,
  each flagged shot is checked against the labelled real shots.
* ``ASSIST_SAME_AS_SCORER`` for every linked assist, comparing its pick with the pick of its
  goal (the goal's refined pick when it has none, as live), and the runner-up it falls back to.

The ball-evidence gate is an auto-confirm gate and is replayed by ``replay-actor-gates``.

With ``refined`` the picks are the #183 refined picks recomputed from the per-frame evidence (as
with ``PASS2_REFINED_ACTOR_MATCHING=true``); otherwise they are the recorded matched tracklets.

Blocks written before #204 hold unfiltered balls: an optional ball filter (the #204 world-static
test, see :func:`~video_analyzer.eval.actor_refinement_replay.static_ball_filter`) removes the
clutter the live scene filter now drops. Blocks written before #205 get the role window the live
pipeline would search now.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import UUID

from video_analyzer.eval.actor_gate_replay import DEFAULT_TOLERANCE_SEC, annotate_orientation
from video_analyzer.eval.actor_refinement_replay import BallFilter, with_role_window
from video_analyzer.eval.period_replay import draft_event_candidate, validate_draft
from video_analyzer.eval.schema import FullMatchGroundTruth
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.assist_scorer_guard import (
    ActorIdentity,
    AssistScorerDecision,
    RankedActor,
    TimedBox,
    carrier_identity,
    decide_assist,
    scorer_distinct_pairs,
)
from video_analyzer.pass2.color_constants import cap_color_rejected
from video_analyzer.pass2.refined_matching import FrameEvidence, refine_event_time, refine_match
from video_analyzer.pass2.shot_direction import ShotDirectionCheck, candidate_shot_direction
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pipeline.orientation import MatchOrientation
from video_analyzer.schemas.request import AnalysisOptions
from video_analyzer.sport.profile import SportProfile

DEFAULT_MIN_CAP_CONFIDENCE: float = AnalysisOptions().min_cap_confidence
"""Cap readings below this are unresolved, as with the default analysis options."""

_FRAME_EVIDENCE_KEY = "frameEvidence"
_MATCHED_KEY = "matchedTracklet"
_TRACK_ID_KEY = "trackId"
_SINGLE_FRAME_KEY = "singleFrameTrackId"
_OCR_KEY = "ocr"
_OBSERVED_COLOR_KEY = "observedCapColor"
_TILE_COLORS_KEY = "tileCapColors"
_EXPECTED_COLOR_KEY = "expectedCapColor"
_OPPONENT_COLOR_KEY = "opponentCapColor"
_NOT_EVALUATED = "not evaluated: no per-frame evidence"


@dataclass(frozen=True, slots=True)
class ShotDirectionRow:
    """The shot-direction verdict of one shot-class draft event."""

    event_index: int
    video_time_sec: float
    event_name: str
    check: ShotDirectionCheck | None
    """``None`` when the record or its per-frame evidence is missing."""
    real_shot: bool | None = None
    """A labelled shot lies within the tolerance; ``None`` without ground truth."""

    @property
    def flagged(self) -> bool:
        return self.check is not None and self.check.inconsistent

    def render(self) -> str:
        label = {True: "real shot", False: "no labelled shot", None: "unlabelled"}[self.real_shot]
        head = f"e{self.event_index:02d} {self.event_name} {self.video_time_sec:.1f}s ({label})"
        check = self.check
        if check is None:
            return f"{head} -> {_NOT_EVALUATED}"
        if check.leg is None:
            return f"{head} -> {check.status}"
        verdict = "FLAGGED" if check.inconsistent else "consistent"
        return (
            f"{head} -> {verdict}: flight {check.leg.start_sec:.2f}-{check.leg.end_sec:.2f}s, "
            f"away speed {check.away_speed:+.3f} (target {check.target_side})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "videoTimeSec": self.video_time_sec,
            "eventName": self.event_name,
            "check": self.check.to_debug_dict() if self.check is not None else None,
            "flagged": self.flagged,
            "realShot": self.real_shot,
        }


@dataclass(frozen=True, slots=True)
class AssistRow:
    """The assist-scorer verdict of one linked assist."""

    event_index: int
    goal_event_index: int
    decision: AssistScorerDecision | None
    """``None`` when a record of the assist or its goal is missing."""
    goal_track_id: int | None = None

    @property
    def flagged(self) -> bool:
        return self.decision is not None and self.decision.flagged

    def render(self) -> str:
        head = f"e{self.event_index:02d} Assist -> goal e{self.goal_event_index:02d}"
        decision = self.decision
        if decision is None:
            return f"{head}: not evaluated: Pass 2 record missing"
        check = decision.check
        verdict = "SAME AS SCORER" if decision.flagged else "distinct"
        return (
            f"{head}: {verdict} by {check.basis} ({check.matching_frames}/{check.shared_frames} "
            f"shared frames), pick T{decision.original_track_id} vs goal T{self.goal_track_id} "
            f"-> final T{decision.final_track_id}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "goalEventIndex": self.goal_event_index,
            "goalTrackId": self.goal_track_id,
            "decision": self.decision.to_debug_dict() if self.decision is not None else None,
            "finalTrackId": self.decision.final_track_id if self.decision is not None else None,
            "flagged": self.flagged,
        }


@dataclass(slots=True)
class GuardrailReplay:
    """Shot-direction and assist-scorer verdicts of one run."""

    shot_rows: list[ShotDirectionRow] = field(default_factory=list)
    assist_rows: list[AssistRow] = field(default_factory=list)
    refined: bool = False
    orientation_resolved: bool = False
    scored: bool = False

    @property
    def flagged_shots(self) -> list[ShotDirectionRow]:
        return [row for row in self.shot_rows if row.flagged]

    @property
    def flagged_real_shots(self) -> list[ShotDirectionRow]:
        """Flagged shots with a labelled real shot nearby: each one is a regression."""
        return [row for row in self.flagged_shots if row.real_shot]

    @property
    def flagged_assists(self) -> list[AssistRow]:
        return [row for row in self.assist_rows if row.flagged]

    def render_lines(self) -> list[str]:
        pick = "refined" if self.refined else "recorded"
        orientation = "resolved" if self.orientation_resolved else "unresolved"
        lines = [
            f"Guardrail replay ({pick} picks, orientation {orientation})",
            f"  SHOT_DIRECTION_INCONSISTENT: {_indices(self.flagged_shots)} flagged of "
            f"{len(self.shot_rows)} shot-class event(s)",
        ]
        if self.scored:
            lines.append(f"  Flagged labelled real shots: {_indices(self.flagged_real_shots)}")
        lines.extend(f"    {row.render()}" for row in self.shot_rows)
        lines.append(
            f"  ASSIST_SAME_AS_SCORER: {_indices(self.flagged_assists)} flagged of "
            f"{len(self.assist_rows)} linked assist(s)"
        )
        lines.extend(f"    {row.render()}" for row in self.assist_rows)
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "refined": self.refined,
            "orientationResolved": self.orientation_resolved,
            "flaggedShotEventIndices": [row.event_index for row in self.flagged_shots],
            "flaggedRealShotEventIndices": (
                [row.event_index for row in self.flagged_real_shots] if self.scored else None
            ),
            "flaggedAssistEventIndices": [row.event_index for row in self.flagged_assists],
            "shots": [row.to_dict() for row in self.shot_rows],
            "assists": [row.to_dict() for row in self.assist_rows],
        }


@dataclass(frozen=True, slots=True)
class _EvidenceSource:
    """Reads a record's per-frame evidence as the live pipeline would see it now."""

    profile: SportProfile
    ball_filter: BallFilter | None = None

    def evidence(
        self, record: Mapping[str, Any] | None, item: Mapping[str, Any]
    ) -> FrameEvidence | None:
        block = record.get(_FRAME_EVIDENCE_KEY) if record is not None else None
        if not isinstance(block, Mapping):
            return None
        evidence = with_role_window(FrameEvidence.from_dict(block), item, self.profile)
        if self.ball_filter is None:
            return evidence
        return self.ball_filter(evidence)[0]


@dataclass(frozen=True, slots=True)
class _RecordPick:
    """The pick of one event rebuilt from its Pass 2 record."""

    identity: ActorIdentity
    ranked: tuple[RankedActor, ...] = ()
    boxes_by_track: Mapping[int, tuple[TimedBox, ...]] = field(default_factory=dict)


def replay_guardrails(
    draft: dict[str, Any],
    records: Mapping[int, Mapping[str, Any]],
    profile: SportProfile,
    *,
    orientation: MatchOrientation | None = None,
    refined: bool = False,
    truth: FullMatchGroundTruth | None = None,
    tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
    min_cap_confidence: float = DEFAULT_MIN_CAP_CONFIDENCE,
    ball_filter: BallFilter | None = None,
) -> GuardrailReplay:
    """Replay the shot-direction and assist-scorer guardrails on a run.

    Args:
        draft: The run's draft; event ``i`` (0-based) is Pass 2 event ``i + 1``.
        records: Pass 2 debug records keyed by 1-based event index.
        profile: Sport profile with the guardrail thresholds.
        orientation: Resolved match orientation (``None``: no shot is evaluated).
        refined: Use the #183 refined picks recomputed from the per-frame evidence.
        truth: Ground truth marking the labelled real shots; ``None`` skips that check.
        tolerance_sec: Time tolerance between a draft event and a labelled shot.
        min_cap_confidence: Cap readings below this count as unresolved.
        ball_filter: Optional filter of the persisted balls (pre-#204 blocks).

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object or a per-frame evidence
            block is malformed.
    """
    validate_draft(draft)
    items: list[dict[str, Any]] = draft.get("events", [])
    events = [draft_event_candidate(item) for item in items]
    annotate_orientation(events, orientation)
    replay = GuardrailReplay(
        refined=refined,
        orientation_resolved=orientation is not None and orientation.is_resolved,
        scored=truth is not None,
    )
    source = _EvidenceSource(profile, ball_filter)
    evidence = [source.evidence(records.get(index + 1), item) for index, item in enumerate(items)]
    draft_shot_ids = {e.definition.event_definition_id for e in events if e.definition.is_shot}
    # A labelled save next to a flagged shot does not prove that the shot was real.
    shot_ids = (set(profile.shot_event_ids) | draft_shot_ids) - profile.shot_stop_event_ids
    for position, event in enumerate(events):
        row = _shot_row(position + 1, event, evidence[position], profile)
        if row is not None:
            replay.shot_rows.append(_scored(row, truth, shot_ids, tolerance_sec))
    lead_to_goal = [index for index, item in enumerate(items) if item.get("isLeadToGoal")]
    for cause, goal in scorer_distinct_pairs(events, lead_to_goal, profile):
        assist = _record_pick(records.get(cause + 1), evidence[cause], refined, min_cap_confidence)
        scorer = _record_pick(records.get(goal + 1), evidence[goal], refined, min_cap_confidence)
        picks = (assist, _with_carrier_fallback(scorer, evidence[goal]))
        replay.assist_rows.append(_assist_row(cause + 1, goal + 1, picks, profile))
    return replay


def _shot_row(
    event_index: int,
    event: Pass1EventCandidate,
    evidence: FrameEvidence | None,
    profile: SportProfile,
) -> ShotDirectionRow | None:
    """The shot-direction row of a shot-class event; ``None`` for any other event."""
    definition = event.definition
    if not definition.is_shot or profile.is_goalkeeper_event(definition.event_definition_id):
        return None
    check = None
    if evidence is not None:
        anchor = evidence.anchor or refine_event_time(evidence)
        frame_size = (evidence.frame_width, evidence.frame_height)
        check = candidate_shot_direction(event, profile, evidence.ball, anchor, frame_size)
    return ShotDirectionRow(event_index, event.video_time_sec, definition.name, check)


def _scored(
    row: ShotDirectionRow,
    truth: FullMatchGroundTruth | None,
    shot_ids: set[UUID],
    tolerance_sec: float,
) -> ShotDirectionRow:
    if truth is None:
        return row
    real = any(
        label.event_definition_id in shot_ids
        and abs(label.video_time_sec - row.video_time_sec) <= tolerance_sec
        for label in truth.ground_truth_events
    )
    return ShotDirectionRow(
        row.event_index, row.video_time_sec, row.event_name, row.check, real_shot=real
    )


def _assist_row(
    event_index: int,
    goal_event_index: int,
    picks: Sequence[_RecordPick | None],
    profile: SportProfile,
) -> AssistRow:
    assist, goal = picks
    if assist is None or goal is None:
        return AssistRow(event_index, goal_event_index, None)
    decision = decide_assist(
        assist.identity,
        goal.identity,
        assist.ranked,
        assist.boxes_by_track,
        goal_event_index,
        profile.pass2_guardrails,
    )
    return AssistRow(event_index, goal_event_index, decision, goal.identity.track_id)


def _record_pick(
    record: Mapping[str, Any] | None,
    evidence: FrameEvidence | None,
    refined: bool,
    min_cap_confidence: float,
) -> _RecordPick | None:
    """The pick, ranking, boxes and confident cap of a record; ``None`` without a record."""
    if record is None:
        return None
    boxes = _boxes_by_track(evidence)
    track_id, ranked = _pick_and_ranking(record, evidence, refined)
    track_boxes = boxes.get(track_id, ()) if track_id is not None else ()
    # The recorded OCR read the recorded tracklet's crops: a refined pick elsewhere has no cap.
    on_recorded = track_id == _recorded_track_id(record)
    cap = _confident_cap(record, min_cap_confidence) if on_recorded else None
    return _RecordPick(ActorIdentity(track_id, track_boxes, cap), ranked, boxes)


def _with_carrier_fallback(
    pick: _RecordPick | None, evidence: FrameEvidence | None
) -> _RecordPick | None:
    """A goal without a pick takes the refined pick of its evidence, as the live guard does."""
    if pick is None or pick.identity.track_id is not None or evidence is None:
        return pick
    carrier = carrier_identity(evidence, pick.identity.cap_number)
    return pick if carrier is None else replace(pick, identity=carrier)


def _pick_and_ranking(
    record: Mapping[str, Any], evidence: FrameEvidence | None, refined: bool
) -> tuple[int | None, tuple[RankedActor, ...]]:
    """The final pick and the ranking it came from, as the live matcher would choose them."""
    if refined and evidence is not None:
        match = refine_match(evidence)
        if match.accepted is not None:
            teams = {track.track_id: track.team_class for track in evidence.tracks}
            ranked = tuple(
                RankedActor(c.track_id, c.score, teams.get(c.track_id, TeamClass.UNKNOWN))
                for c in match.candidates
            )
            return match.accepted.track_id, ranked
        # Live keeps the single-frame pick when refinement accepts nothing.
        return _single_frame_track_id(record), _single_frame_ranking(record)
    return _recorded_track_id(record), _single_frame_ranking(record)


def _single_frame_track_id(record: Mapping[str, Any]) -> int | None:
    """The single-frame pick of a record written with refinement on (``None`` when it made none).

    Older records hold no ``singleFrameTrackId``: their recorded pick is the single-frame one.
    """
    if _SINGLE_FRAME_KEY not in record:
        return _recorded_track_id(record)
    track_id = record[_SINGLE_FRAME_KEY]
    return int(track_id) if track_id is not None else None


def _recorded_track_id(record: Mapping[str, Any]) -> int | None:
    matched = record.get(_MATCHED_KEY)
    track_id = matched.get(_TRACK_ID_KEY) if isinstance(matched, Mapping) else None
    return int(track_id) if track_id is not None else None


def _single_frame_ranking(record: Mapping[str, Any]) -> tuple[RankedActor, ...]:
    return tuple(
        RankedActor(
            int(candidate[_TRACK_ID_KEY]),
            float(candidate["finalScore"]),
            TeamClass(str((candidate.get("team") or {}).get("teamClass") or TeamClass.UNKNOWN)),
        )
        for candidate in record.get("candidates", [])
        if candidate.get("finalScore") is not None
    )


def _confident_cap(record: Mapping[str, Any], min_confidence: float) -> int | None:
    """The recorded cap reading when it is confident and the live cap color guard accepts it."""
    ocr = record.get(_OCR_KEY)
    if not isinstance(ocr, Mapping) or float(ocr.get("confidence") or 0.0) < min_confidence:
        return None
    if _ocr_color_rejected(ocr):
        return None
    cap = ocr.get("resolvedCapNumber")
    return int(cap) if cap is not None else None


def _ocr_color_rejected(ocr: Mapping[str, Any]) -> bool:
    return cap_color_rejected(
        ocr.get(_OBSERVED_COLOR_KEY),
        tuple(ocr.get(_TILE_COLORS_KEY) or ()),
        ocr.get(_EXPECTED_COLOR_KEY),
        ocr.get(_OPPONENT_COLOR_KEY),
    )


def _boxes_by_track(evidence: FrameEvidence | None) -> dict[int, tuple[TimedBox, ...]]:
    if evidence is None:
        return {}
    return {
        track.track_id: tuple((sample.video_time_sec, sample.bbox) for sample in track.samples)
        for track in evidence.tracks
    }


def _indices(rows: Sequence[ShotDirectionRow] | Sequence[AssistRow]) -> str:
    return ", ".join(f"e{row.event_index:02d}" for row in rows) or "none"
