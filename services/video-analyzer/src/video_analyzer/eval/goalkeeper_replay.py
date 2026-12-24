"""Offline replay of the deterministic goalkeeper attribution (#180) on an existing draft.

The replay never calls a model. It re-attributes every strict goalkeeper row of a draft
(conceded goal, save) with :func:`attribute_goalkeeper`, using the snapshot lineup, the draft's
own exclusion rows and its stoppage anchors. Pass 2 actor reasons of the old attribution
(tracklet, OCR and gate reasons) are dropped first; event-level reasons are kept.

With a full-match ground truth it also reports, per labelled goalkeeper event, whether the draft
row paired with it carries the same definition and ranks the labelled cap first. Rows are paired
through the coach mapping (``mapped``) when the draft still carries the mapped event ids, and by
time (``time``) within the tolerance.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

from video_analyzer.eval.full_match import (
    EventPairing,
    MatchMode,
    Ratio,
    mapped_rows_resolved,
    pair_events_by_time,
    pair_events_mapped,
)
from video_analyzer.eval.period_replay import (
    draft_anchor_candidates,
    draft_event_candidate,
    validate_draft,
)
from video_analyzer.eval.schema import EvalDraft, FullMatchGroundTruth, GroundTruthEvent
from video_analyzer.pass1.dead_time_filter import build_stoppage_intervals
from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.pass2.cap_color_retry import REVIEW_OCR_CAP_COLOR_RETRY
from video_analyzer.pass2.failure_reasons import (
    REVIEW_ACTOR_TEAM_UNVERIFIED,
    REVIEW_ASSIST_SAME_AS_SCORER,
    REVIEW_BALL_EVIDENCE_MISSING,
    REVIEW_CONFLICTING_EVENT_NEARBY,
    REVIEW_GOAL_SIDE_INCONSISTENT,
    REVIEW_GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT,
    REVIEW_LOW_ACTOR_MARGIN,
    REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
    REVIEW_OCR_CAP_COLOR_MISMATCH,
    REVIEW_SHOT_ACTOR_AMBIGUOUS,
    REVIEW_SHOT_DIRECTION_INCONSISTENT,
    REVIEW_WEAK_ACTOR_MATCH,
    Pass2FailureReason,
)
from video_analyzer.pass2.goalkeeper_attribution import (
    GOALKEEPER_ATTRIBUTION_REASONS,
    GoalkeeperAttribution,
    GoalkeeperContext,
    GoalkeeperRules,
    attribute_goalkeeper,
    collect_attributed_exclusions,
    exclusion_actor_id,
    goalkeeper_entries,
)
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import SportProfile, resolve_exclusion_duration_sec

DEFAULT_TOLERANCE_SEC: float = 5.0

PASS2_ACTOR_REASONS: frozenset[str] = frozenset(
    {
        *(str(reason) for reason in Pass2FailureReason),
        REVIEW_WEAK_ACTOR_MATCH,
        REVIEW_ACTOR_TEAM_UNVERIFIED,
        REVIEW_OCR_CAP_COLOR_MISMATCH,
        REVIEW_GOALKEEPER_ACTOR_ON_FIELD_ONLY_EVENT,
        REVIEW_SHOT_ACTOR_AMBIGUOUS,
        REVIEW_CONFLICTING_EVENT_NEARBY,
        REVIEW_GOAL_SIDE_INCONSISTENT,
        REVIEW_LOW_ACTOR_MARGIN,
        REVIEW_BALL_EVIDENCE_MISSING,
        REVIEW_NON_POSSESSION_ACTOR_AMBIGUOUS,
        REVIEW_ASSIST_SAME_AS_SCORER,
        REVIEW_SHOT_DIRECTION_INCONSISTENT,
        "LOW_CAP_CONFIDENCE",
        "MISSING_ACTOR_SPATIAL_HINT",
        "TIED_ACTOR_TRACKLET_MATCH",
        "AMBIGUOUS_CAP_DETECTION",
        "DUPLICATE_CAP_NUMBER_IN_LINEUP",
        "GOALKEEPER_EVENT_NON_GOALKEEPER_ACTOR",
        "CAP_COLOR_HINT_MISMATCH",
    }
)
"""Reasons produced by the Pass 2 actor attribution; the replay replaces them."""

# A color-retried reading (#208) comes from a second pick, so it never identifies an exclusion.
_EXCLUSION_BLOCKING_REASONS = PASS2_ACTOR_REASONS | {REVIEW_OCR_CAP_COLOR_RETRY}

_RANKED_FIRST = "ranked_first"
_RANKED_LOWER = "ranked_lower"
_RELABELLED = "relabelled"
_MISSING = "missing"


@dataclass(frozen=True, slots=True)
class GoalkeeperRow:
    """One strict goalkeeper row of the draft before and after the replay."""

    event_index: int
    video_time_sec: float
    event_name: str
    caps_before: tuple[int, ...]
    auto_confirmed_before: int | None
    """Cap the draft auto-confirmed on this row, ``None`` when it was in review."""
    caps_after: tuple[int, ...]
    needs_review_after: bool
    reason_code: str | None
    resolved_cap_after: int | None = None
    """Cap the replay resolved on this row (in review or not), ``None`` when unresolved."""

    def render(self) -> str:
        before = (
            f"auto-confirmed #{self.auto_confirmed_before}"
            if self.auto_confirmed_before is not None
            else f"review {_caps(self.caps_before)}"
        )
        after = "review" if self.needs_review_after else "auto-confirmed"
        if self.resolved_cap_after is not None and self.needs_review_after:
            after = f"review resolved #{self.resolved_cap_after}"
        return (
            f"e{self.event_index:02d} {self.event_name} {self.video_time_sec:.1f}s: {before} -> "
            f"{after} {_caps(self.caps_after)} ({self.reason_code or 'single goalkeeper'})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventIndex": self.event_index,
            "videoTimeSec": self.video_time_sec,
            "eventName": self.event_name,
            "capsBefore": list(self.caps_before),
            "autoConfirmedBefore": self.auto_confirmed_before,
            "capsAfter": list(self.caps_after),
            "needsReviewAfter": self.needs_review_after,
            "resolvedCapAfter": self.resolved_cap_after,
            "reasonCode": self.reason_code,
        }


@dataclass(frozen=True, slots=True)
class LabelOutcome:
    """What the replayed draft offers for one labelled goalkeeper event."""

    label_time_sec: float
    label_name: str
    cap_number: int | None
    event_index: int | None
    outcome: str

    @property
    def ranked_first(self) -> bool:
        return self.outcome == _RANKED_FIRST

    def to_dict(self) -> dict[str, Any]:
        return {
            "labelTimeSec": self.label_time_sec,
            "labelName": self.label_name,
            "capNumber": self.cap_number,
            "eventIndex": self.event_index,
            "outcome": self.outcome,
        }


@dataclass(slots=True)
class GoalkeeperReplay:
    """Replayed goalkeeper rows of a draft and, optionally, their score per pairing mode."""

    goalkeeper_caps: tuple[int, ...] = ()
    starting_goalkeeper_cap: int | None = None
    rows: list[GoalkeeperRow] = field(default_factory=list)
    labels: dict[str, list[LabelOutcome]] = field(default_factory=dict)
    draft: dict[str, Any] = field(default_factory=dict)

    @property
    def goalkeeper_only(self) -> bool:
        """Every replayed row lists goalkeepers only."""
        caps = set(self.goalkeeper_caps)
        return all(set(row.caps_after) <= caps for row in self.rows)

    @property
    def all_in_review(self) -> bool:
        return all(row.needs_review_after for row in self.rows)

    @property
    def resolved_to_starting_goalkeeper(self) -> list[GoalkeeperRow]:
        """Rows resolved to the hinted starting goalkeeper (#201), always in review."""
        start = self.starting_goalkeeper_cap
        return [
            row
            for row in self.rows
            if start is not None and row.resolved_cap_after == start and row.needs_review_after
        ]

    @property
    def field_player_auto_confirms_before(self) -> list[GoalkeeperRow]:
        """Rows the draft had auto-confirmed on a player who is not a goalkeeper."""
        caps = set(self.goalkeeper_caps)
        return [
            row
            for row in self.rows
            if row.auto_confirmed_before is not None and row.auto_confirmed_before not in caps
        ]

    def ranked_first(self, mode: str, label_name: str | None = None) -> Ratio:
        outcomes = [
            item
            for item in self.labels.get(mode, [])
            if label_name is None or item.label_name == label_name
        ]
        return Ratio.of(sum(1 for item in outcomes if item.ranked_first), len(outcomes))

    def render_lines(self) -> list[str]:
        start = self.starting_goalkeeper_cap
        hint = _caps(() if start is None else (start,))
        lines = [
            "Goalkeeper attribution replay",
            f"  Goalkeepers in lineup: {_caps(self.goalkeeper_caps)}; starting hint: {hint}",
            f"  Goalkeeper rows: {len(self.rows)}; goalkeeper-only candidates: "
            f"{self.goalkeeper_only}; all in review: {self.all_in_review}",
            f"  Resolved to the starting goalkeeper: "
            f"{len(self.resolved_to_starting_goalkeeper)}/{len(self.rows)}",
            f"  Field-player auto-confirms before: {len(self.field_player_auto_confirms_before)}",
        ]
        lines.extend(f"    {row.render()}" for row in self.rows)
        for mode, outcomes in self.labels.items():
            names = sorted({item.label_name for item in outcomes})
            per_name = ", ".join(
                f"{name} {self.ranked_first(mode, name).render()}" for name in names
            )
            lines.append(
                f"  Labelled cap ranked first ({mode}): {self.ranked_first(mode).render()} "
                f"({per_name})"
            )
            lines.extend(
                f"    {item.label_name} {item.label_time_sec:.1f}s -> {item.outcome}"
                for item in outcomes
                if not item.ranked_first
            )
        return lines

    def to_dict(self) -> dict[str, Any]:
        return {
            "goalkeeperCaps": list(self.goalkeeper_caps),
            "startingGoalkeeperCap": self.starting_goalkeeper_cap,
            "goalkeeperOnly": self.goalkeeper_only,
            "allInReview": self.all_in_review,
            "resolvedToStartingGoalkeeper": [
                row.event_index for row in self.resolved_to_starting_goalkeeper
            ],
            "fieldPlayerAutoConfirmsBefore": [
                row.event_index for row in self.field_player_auto_confirms_before
            ],
            "rows": [row.to_dict() for row in self.rows],
            "labels": {
                mode: {
                    "rankedFirst": asdict(self.ranked_first(mode)),
                    "outcomes": [item.to_dict() for item in outcomes],
                }
                for mode, outcomes in self.labels.items()
            },
        }


def replay_goalkeepers(
    draft: dict[str, Any],
    lineup: Sequence[LineupEntry],
    profile: SportProfile,
    starting_goalkeeper_cap: int | None = None,
    truth: FullMatchGroundTruth | None = None,
    tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
    event_catalog: Sequence[EventDefinition] = (),
) -> GoalkeeperReplay:
    """Re-attribute the strict goalkeeper rows of ``draft`` (the input is not mutated).

    Args:
        draft: Draft of an earlier run.
        lineup: Lineup of the tracked team.
        profile: Sport profile of the match.
        starting_goalkeeper_cap: Cap of the starting goalkeeper, if it is known.
        truth: Labels to score the replayed rows against.
        tolerance_sec: Largest time difference between a row and its label.
        event_catalog: Event definitions of the snapshot, which tell how long an exclusion
            lasts; without them the default of the profile counts.
    """
    validate_draft(draft)
    replayed = copy.deepcopy(draft)
    items: list[dict[str, Any]] = replayed.get("events", [])
    rules = GoalkeeperRules.for_profile(profile)
    events = [draft_event_candidate(item) for item in items]
    context = GoalkeeperContext(
        lineup=lineup,
        profile=profile,
        starting_goalkeeper_cap=starting_goalkeeper_cap,
        exclusions=collect_attributed_exclusions(
            [(event, _exclusion_actor(item)) for event, item in zip(events, items, strict=True)],
            rules,
        ),
        stoppage_intervals=build_stoppage_intervals(
            draft_anchor_candidates(replayed), include_unverified_trailing=False
        ),
        exclusion_lookback_sec=resolve_exclusion_duration_sec(profile, event_catalog),
    )
    replay = GoalkeeperReplay(
        goalkeeper_caps=tuple(entry.number for entry in goalkeeper_entries(lineup, profile)),
        starting_goalkeeper_cap=starting_goalkeeper_cap,
        draft=replayed,
    )
    for position, (event, item) in enumerate(zip(events, items, strict=True)):
        if rules.applies_to(event.definition.event_definition_id):
            attribution = attribute_goalkeeper(_without_actor_reasons(event), context)
            replay.rows.append(_row(position + 1, event, item, attribution))
            _write_attribution(item, attribution)
    if truth is not None:
        replay.labels = _score_labels(replayed, truth, rules, tolerance_sec)
    return replay


def _exclusion_actor(item: Mapping[str, Any]) -> UUID | None:
    """Lineup entry a draft event counts against if it is an exclusion, as in the pipeline."""
    value = item.get("matchLineupId")
    candidates = item.get("candidateLineupIds") or []
    return exclusion_actor_id(
        UUID(str(value)) if value else None,
        [UUID(str(candidate["matchLineupId"])) for candidate in candidates],
        _EXCLUSION_BLOCKING_REASONS.intersection(item.get("reviewReasons") or []),
    )


def _without_actor_reasons(event: Pass1EventCandidate) -> Pass1EventCandidate:
    """Keep the event-level review reasons only, as the pipeline sees them before Pass 2.

    Goalkeeper reason codes of an earlier attribution are dropped too: the current lineup
    decides them again. ``OPPONENT_GOALKEEPER_SIDE`` is kept and re-checked (never duplicated).
    """
    recomputed = PASS2_ACTOR_REASONS | GOALKEEPER_ATTRIBUTION_REASONS
    event.review_reasons = [r for r in event.review_reasons if r not in recomputed]
    event.needs_review = False
    return event


def _row(
    index: int,
    event: Pass1EventCandidate,
    item: Mapping[str, Any],
    attribution: GoalkeeperAttribution,
) -> GoalkeeperRow:
    caps_before = tuple(int(c["capNumber"]) for c in item.get("candidateLineupIds") or [])
    confirmed = item.get("matchLineupId") is not None and not item.get("needsReview")
    return GoalkeeperRow(
        event_index=index,
        video_time_sec=event.video_time_sec,
        event_name=_event_name(item),
        caps_before=caps_before,
        auto_confirmed_before=item.get("resolvedCapNumber") if confirmed else None,
        caps_after=tuple(c.cap_number for c in attribution.candidate_lineup_ids),
        needs_review_after=attribution.needs_review,
        reason_code=attribution.reason_code,
        resolved_cap_after=attribution.resolved_cap_number,
    )


def _write_attribution(item: dict[str, Any], attribution: GoalkeeperAttribution) -> None:
    item.update(
        matchLineupId=str(attribution.match_lineup_id) if attribution.match_lineup_id else None,
        resolvedCapNumber=attribution.resolved_cap_number,
        capConfidence=None,
        candidateLineupIds=[
            c.model_dump(mode="json", by_alias=True) for c in attribution.candidate_lineup_ids
        ],
        needsReview=attribution.needs_review,
        reviewReasons=list(attribution.review_reasons),
    )


def _score_labels(
    draft: dict[str, Any],
    truth: FullMatchGroundTruth,
    rules: GoalkeeperRules,
    tolerance_sec: float,
) -> dict[str, list[LabelOutcome]]:
    """Score each labelled strict goalkeeper event per available pairing mode."""
    view = EvalDraft.model_validate(draft)
    pairings: dict[str, EventPairing] = {}
    if mapped_rows_resolved(view, truth) > 0:
        pairings[MatchMode.MAPPED.value] = pair_events_mapped(view, truth)
    pairings[MatchMode.TIME.value] = pair_events_by_time(view, truth, tolerance_sec)
    items: list[dict[str, Any]] = draft.get("events", [])
    labelled = [
        (index, label)
        for index, label in enumerate(truth.ground_truth_events)
        if rules.applies_to(EventDefinitionId(label.event_definition_id))
    ]
    return {
        mode: [_label_outcome(label, index, pairing, items) for index, label in labelled]
        for mode, pairing in pairings.items()
    }


def _label_outcome(
    label: GroundTruthEvent,
    truth_index: int,
    pairing: EventPairing,
    items: Sequence[Mapping[str, Any]],
) -> LabelOutcome:
    draft_index = next(
        (d_idx for d_idx, t_idx in pairing.pairs.items() if t_idx == truth_index), None
    )
    return LabelOutcome(
        label_time_sec=label.video_time_sec,
        label_name=label.short_name or str(label.event_definition_id),
        cap_number=label.cap_number,
        event_index=draft_index + 1 if draft_index is not None else None,
        outcome=_outcome(label, items[draft_index] if draft_index is not None else None),
    )


def _outcome(label: GroundTruthEvent, item: Mapping[str, Any] | None) -> str:
    if item is None:
        return _MISSING
    if UUID(str(item.get("eventDefinitionId"))) != label.event_definition_id:
        return _RELABELLED
    candidates = item.get("candidateLineupIds") or []
    top = int(candidates[0]["capNumber"]) if candidates else None
    return _RANKED_FIRST if top in label.accepted_cap_numbers else _RANKED_LOWER


def _event_name(item: Mapping[str, Any]) -> str:
    name = str(item.get("eventName") or item.get("promptCode") or "event")
    if item.get("isPositive") is False and name == "Goal":
        return "Goal conceded"
    return name


def _caps(caps: Sequence[int]) -> str:
    return "[" + ", ".join(f"#{cap}" for cap in caps) + "]" if caps else "[]"
