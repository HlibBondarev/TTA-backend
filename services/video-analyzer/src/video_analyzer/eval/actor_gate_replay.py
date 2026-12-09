"""Offline replay of the Pass 2 auto-confirm gates (#179) on a draft plus its Pass 2 debug JSON.

The replay never calls a model: it re-evaluates :func:`evaluate_gates` on every event the
draft auto-confirmed, using the actor scores persisted in ``event_NNN_pass2.json``, and reports
which auto-confirms the gates send to review. With a full-match ground truth it also scores the
precision of the auto-confirms before and after the gates.

The gates only ever add review: an event that was already in review is never promoted, so the
replay starts from the draft's auto-confirms. Only those auto-confirms need a Pass 2 record. An
auto-confirm whose record is absent from the debug directory is reported as not evaluated (the
replay is then incomplete); a record without a matched tracklet is evaluated without actor
evidence, as the pipeline does.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import UUID

from video_analyzer.eval.full_match import Ratio
from video_analyzer.eval.period_replay import draft_event_candidate, validate_draft
from video_analyzer.eval.schema import FullMatchGroundTruth, GroundTruthEvent
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.auto_confirm_gates import runner_up_margin, verified_conflict_indices
from video_analyzer.pass2.lineup_matcher import ActorEvidence, GateSignals, evaluate_gates
from video_analyzer.pass2.team_classifier import TeamClass
from video_analyzer.pipeline.orientation import MatchOrientation
from video_analyzer.sport.profile import SportProfile

DEFAULT_TOLERANCE_SEC: float = 5.0
PASS2_RECORD_GLOB = "event_*_pass2.json"

_EVENT_INDEX_KEY = "eventIndex"
_REVIEW_REASONS_KEY = "reviewReasons"
_MATCHED_KEY = "matchedTracklet"
_TRACK_ID_KEY = "trackId"
_BALL_BONUS_KEY = "ballBonus"
_BALL_EVIDENCE_KEY = "ballEvidence"
_CARRIER_KEYS = ("possession", "origin")
_CANDIDATES_KEY = "candidates"
_REFINED_MATCH_KEY = "refinedMatch"
_PRESENT_KEY = "present"


@dataclass(frozen=True, slots=True)
class GateReplayRow:
    """One draft auto-confirm and the gates that now block it."""

    event_index: int
    video_time_sec: float
    event_name: str
    cap_number: int | None
    runner_up_margin: float | None
    blocked_by: tuple[str, ...]
    correct: bool | None
    record_missing: bool = False
    """The Pass 2 debug record is absent, so the row was not evaluated."""

    @property
    def kept(self) -> bool:
        return not self.record_missing and not self.blocked_by

    def render(self) -> str:
        verdict = {True: "correct", False: "wrong", None: "unlabelled"}[self.correct]
        outcome = "kept" if self.kept else "review: " + ", ".join(self.blocked_by)
        if self.record_missing:
            outcome = "not evaluated: Pass 2 record missing"
        margin = "n/a" if self.runner_up_margin is None else f"{self.runner_up_margin:.4f}"
        return (
            f"e{self.event_index:02d} {self.event_name} {self.video_time_sec:.1f}s "
            f"#{self.cap_number} (margin {margin}, {verdict}) -> {outcome}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "videoTimeSec": self.video_time_sec,
            "eventName": self.event_name,
            "capNumber": self.cap_number,
            "runnerUpMargin": self.runner_up_margin,
            "blockedBy": list(self.blocked_by),
            "correct": self.correct,
            "recordMissing": self.record_missing,
        }


@dataclass(slots=True)
class ActorGateReplay:
    """Auto-confirms of a draft before and after the gates."""

    rows: list[GateReplayRow] = field(default_factory=list)
    min_actor_margin: float | None = None
    orientation_resolved: bool = False
    scored: bool = False

    @property
    def kept_rows(self) -> list[GateReplayRow]:
        return [row for row in self.rows if row.kept]

    @property
    def precision_before(self) -> Ratio:
        return _precision(self.rows)

    @property
    def precision_after(self) -> Ratio:
        return _precision(self.kept_rows)

    @property
    def lost_correct(self) -> list[GateReplayRow]:
        """Correct auto-confirms the gates send to review (unevaluated rows excluded)."""
        return [row for row in self.rows if row.correct and row.blocked_by]

    @property
    def missing_record_rows(self) -> list[GateReplayRow]:
        """Auto-confirms that could not be evaluated because their Pass 2 record is absent."""
        return [row for row in self.rows if row.record_missing]

    @property
    def complete(self) -> bool:
        return not self.missing_record_rows

    def to_dict(self) -> dict[str, Any]:
        before, after = self.precision_before, self.precision_after
        return {
            "complete": self.complete,
            "missingRecordEventIndices": [row.event_index for row in self.missing_record_rows],
            "minActorMargin": self.min_actor_margin,
            "orientationResolved": self.orientation_resolved,
            "autoConfirmsBefore": len(self.rows),
            "autoConfirmsAfter": len(self.kept_rows),
            "precisionBefore": before.value if self.scored else None,
            "precisionAfter": after.value if self.scored else None,
            "correctBefore": before.numerator if self.scored else None,
            "correctAfter": after.numerator if self.scored else None,
            "keptEventIndices": [row.event_index for row in self.kept_rows],
            "lostCorrectEventIndices": [row.event_index for row in self.lost_correct],
            "rows": [row.to_dict() for row in self.rows],
        }


def load_pass2_records(debug_dir: Path) -> dict[int, dict[str, Any]]:
    """Read every ``event_NNN_pass2.json`` of a debug directory, keyed by event index.

    Raises:
        ValueError: When the directory is missing or a record is not a JSON object with an
            integer ``eventIndex``.
    """
    root = Path(debug_dir)
    if not root.is_dir():
        raise ValueError(f"debug directory not found: {root}")
    records: dict[int, dict[str, Any]] = {}
    for path in sorted(root.glob(PASS2_RECORD_GLOB)):
        payload = json.loads(path.read_text(encoding="utf-8"))
        index = payload.get(_EVENT_INDEX_KEY) if isinstance(payload, dict) else None
        if not isinstance(index, int):
            raise ValueError(f"{path.name} has no integer '{_EVENT_INDEX_KEY}'.")
        records[index] = payload
    return records


def replay_actor_gates(
    draft: dict[str, Any],
    records: Mapping[int, Mapping[str, Any]],
    profile: SportProfile,
    *,
    orientation: MatchOrientation | None = None,
    min_actor_margin: float | None = None,
    truth: FullMatchGroundTruth | None = None,
    tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
) -> ActorGateReplay:
    """Re-evaluate the auto-confirm gates on every auto-confirm of ``draft``.

    Args:
        draft: The analyzed draft; event ``i`` (0-based) is Pass 2 event ``i + 1``.
        records: Pass 2 debug records keyed by 1-based event index (see
            :func:`load_pass2_records`).
        orientation: Resolved match orientation for the goal-side gate (``None``: unresolved).
        min_actor_margin: Threshold of the optional ``LOW_ACTOR_MARGIN`` gate.
        truth: Ground truth used to judge each auto-confirm; ``None`` skips scoring.
        tolerance_sec: Time tolerance between a draft event and its labelled event.

    Raises:
        ValueError: When ``draft`` is not a draft-shaped JSON object.
    """
    validate_draft(draft)
    items: list[dict[str, Any]] = draft.get("events", [])
    events = [draft_event_candidate(item) for item in items]
    annotate_orientation(events, orientation)
    conflicts = verified_conflict_indices(events)
    replay = ActorGateReplay(
        min_actor_margin=min_actor_margin,
        orientation_resolved=orientation is not None and orientation.is_resolved,
        scored=truth is not None,
    )
    labels = truth.ground_truth_events if truth is not None else ()
    for position, (item, event) in enumerate(zip(items, events, strict=True)):
        if not _is_auto_confirm(item):
            continue
        record = records.get(position + 1)
        evidence = _actor_evidence(record) if record is not None else None
        signals = GateSignals(position in conflicts, min_actor_margin)
        outcomes = {} if record is None else evaluate_gates(event, profile, evidence, signals)
        cap = item.get("resolvedCapNumber")
        replay.rows.append(
            GateReplayRow(
                event_index=position + 1,
                video_time_sec=event.video_time_sec,
                event_name=event.definition.name,
                cap_number=cap,
                runner_up_margin=evidence.runner_up_margin if evidence else None,
                blocked_by=tuple(reason for reason, blocked in outcomes.items() if blocked),
                correct=_is_correct(event, cap, labels, tolerance_sec) if truth else None,
                record_missing=record is None,
            )
        )
    return replay


def gated_draft(draft: dict[str, Any], replay: ActorGateReplay) -> dict[str, Any]:
    """Return a copy of ``draft`` where every blocked auto-confirm is sent to review.

    The blocked event keeps its ranked ``candidateLineupIds``, loses ``matchLineupId`` and
    ``resolvedCapNumber`` as the pipeline does, and gets the gate reasons. An auto-confirm whose
    Pass 2 record is missing was not evaluated and stays as it is. ``draft`` is unchanged.
    """
    gated = copy.deepcopy(draft)
    items: list[dict[str, Any]] = gated.get("events", [])
    for row in replay.rows:
        if not row.blocked_by:
            continue
        item = items[row.event_index - 1]
        reasons = list(item.get(_REVIEW_REASONS_KEY) or [])
        reasons.extend(reason for reason in row.blocked_by if reason not in reasons)
        item.update(
            matchLineupId=None, resolvedCapNumber=None, needsReview=True, reviewReasons=reasons
        )
    return gated


def annotate_orientation(
    events: Sequence[Pass1EventCandidate], orientation: MatchOrientation | None
) -> None:
    """Store the orientation side on every event, as the pipeline does before Pass 2."""
    if orientation is None:
        return
    for event in events:
        event.orientation_defended_side = orientation.defended_side(event.period_number)
        event.orientation_period_number = event.period_number


def _is_auto_confirm(item: Mapping[str, Any]) -> bool:
    return item.get("matchLineupId") is not None and not item.get("needsReview")


def _actor_evidence(record: Mapping[str, Any]) -> ActorEvidence | None:
    """Rebuild the actor evidence from a debug record (``None`` without a matched tracklet)."""
    matched = record.get(_MATCHED_KEY)
    if not isinstance(matched, Mapping):
        return None
    scores = [
        float(candidate["finalScore"])
        for candidate in record.get(_CANDIDATES_KEY, [])
        if candidate.get("finalScore") is not None
    ]
    team_class = str(matched.get("teamClass") or TeamClass.UNKNOWN)
    return ActorEvidence(
        match_score=float(matched.get("matchScore") or 0.0),
        team_class=TeamClass(team_class),
        runner_up_margin=runner_up_margin(scores),
        has_ball_evidence=record_ball_evidence(record),
    )


def record_ball_evidence(record: Mapping[str, Any]) -> bool | None:
    """Whether a record's matched tracklet was near the ball or held it (#207).

    Records written since #207 carry the live decision; older ones are rebuilt from the
    single-frame ``ballBonus`` and, when refined matching ran, the carrier vote. ``None`` when
    the record holds neither (the gate is then not evaluated).
    """
    matched = record.get(_MATCHED_KEY)
    if not isinstance(matched, Mapping):
        return None
    persisted = matched.get(_BALL_EVIDENCE_KEY)
    if isinstance(persisted, Mapping):
        return bool(persisted.get(_PRESENT_KEY))
    values = _ball_values(record, matched.get(_TRACK_ID_KEY))
    return max(values) > 0.0 if values else None


def _ball_values(record: Mapping[str, Any], track_id: Any) -> list[float]:
    """Persisted ball bonus and carrier values of ``track_id`` (empty when none was recorded)."""
    values = [
        float(candidate.get(_BALL_BONUS_KEY) or 0.0)
        for candidate in record.get(_CANDIDATES_KEY, [])
        if candidate.get(_TRACK_ID_KEY) == track_id and _BALL_BONUS_KEY in candidate
    ]
    refined = record.get(_REFINED_MATCH_KEY)
    carriers = refined.get(_CANDIDATES_KEY, []) if isinstance(refined, Mapping) else []
    for carrier in carriers:
        if carrier.get(_TRACK_ID_KEY) == track_id:
            values.extend(float(carrier.get(key) or 0.0) for key in _CARRIER_KEYS)
    return values


def _is_correct(
    event: Pass1EventCandidate,
    cap_number: int | None,
    labels: Sequence[GroundTruthEvent],
    tolerance_sec: float,
) -> bool:
    """True when a labelled event of the same definition and cap lies within the tolerance."""
    definition_id = UUID(str(event.definition.event_definition_id))
    return any(
        label.event_definition_id == definition_id
        and abs(label.video_time_sec - event.video_time_sec) <= tolerance_sec
        and cap_number is not None
        and cap_number in _label_caps(label)
        for label in labels
    )


def _label_caps(label: GroundTruthEvent) -> set[int]:
    caps = set(label.cap_number_candidates or ())
    if label.cap_number is not None:
        caps.add(label.cap_number)
    return caps


def _precision(rows: Sequence[GateReplayRow]) -> Ratio:
    return Ratio.of(sum(1 for row in rows if row.correct), len(rows))
