"""Pure helpers applying verifier verdicts (or fail-open markers) to Pass 1 candidates."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from video_analyzer.pass1.bbox import clip_time_to_video_time, normalize_bbox
from video_analyzer.pass1.models import (
    ACTING_TEAM_OPPONENT,
    ACTING_TEAM_TRACKED,
    ACTING_TEAM_UNKNOWN,
    ActingTeam,
    LabelConflictGroup,
    Pass1AnchorCandidate,
    Pass1EventCandidate,
)
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import (
    STOPPAGE_REASON_NOT_CLOCK_STOPPING,
    SportProfile,
    StoppageClockRule,
    goal_cues_confirm_goal,
)
from video_analyzer.verifier.models import (
    GOAL_CONFIRMATION_CUES_MISSING,
    LOW_VERIFIER_CONFIDENCE_REASON,
    LOW_VERIFIER_CONFIDENCE_THRESHOLD,
    RELABEL_REJECTED_REASON,
    RETIME_REJECTED_REASON,
    UNVERIFIED_REASON,
    GoalCauseVerdict,
    VerdictKind,
    VerifierVerdict,
)

_TIME_DECIMALS: int = 3


def _add_reason(candidate: Pass1EventCandidate, reason: str) -> None:
    candidate.needs_review = True
    if reason not in candidate.review_reasons:
        candidate.review_reasons.append(reason)


def mark_event_unverified(candidate: Pass1EventCandidate) -> None:
    """Fail open: keep the candidate but flag it for review as ``UNVERIFIED``."""
    _add_reason(candidate, UNVERIFIED_REASON)


def mark_anchor_unverified(anchor: Pass1AnchorCandidate) -> None:
    """Fail open: keep the anchor but flag it for review."""
    anchor.needs_review = True
    anchor.verified = False


def prefer_relabel_over_drop(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    catalog: Mapping[str, EventDefinition],
    profile: SportProfile,
) -> VerifierVerdict:
    """Turn a ``drop`` that names an allowed relabel target into that ``relabel``.

    The prompt asks for ``relabel`` whenever a confusable counterpart fits the clip; a ``drop``
    that still names such a counterpart is read the same way, so a real event is not lost.
    """
    if verdict.verdict != VerdictKind.DROP:
        return verdict
    target = catalog.get(verdict.relabel_prompt_code or "")
    if target is None or not profile.can_relabel(
        candidate.definition.event_definition_id, target.event_definition_id
    ):
        return verdict
    return verdict.model_copy(update={"verdict": VerdictKind.RELABEL})


def _resolve_relabel(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    catalog: Mapping[str, EventDefinition],
    profile: SportProfile,
) -> EventDefinition:
    """Return the relabel target when it is an allowed relabel of the label, else the label."""
    current = candidate.definition
    if verdict.verdict != VerdictKind.RELABEL:
        return current
    target = catalog.get(verdict.relabel_prompt_code or "")
    if target is None or not profile.can_relabel(
        current.event_definition_id, target.event_definition_id
    ):
        _add_reason(candidate, RELABEL_REJECTED_REASON)
        return current
    return target


def _non_goal_relabel_target(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    catalog: Mapping[str, EventDefinition],
    profile: SportProfile,
) -> EventDefinition | None:
    """The verdict's relabel target when it is an allowed, non-goal relabel of the candidate."""
    target = catalog.get(verdict.relabel_prompt_code or "")
    if target is None or target.event_definition_id in profile.goal_event_ids:
        return None
    if not profile.can_relabel(
        candidate.definition.event_definition_id, target.event_definition_id
    ):
        return None
    return target


def _apply_goal_cue_rule(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    definition: EventDefinition,
    catalog: Mapping[str, EventDefinition],
    profile: SportProfile,
) -> EventDefinition:
    """Confirm a goal from the verifier's post-goal cues (#212).

    Applies only when ``definition`` (the label after any relabel) is a goal and the verdict
    reported ``goal_cues``; a verdict without cues fails open. Cues that do not confirm the goal
    apply the verdict's non-goal relabel target, even under a ``keep`` verdict; without such a
    target the goal is kept and flagged ``GOAL_CONFIRMATION_CUES_MISSING``.
    """
    if verdict.goal_cues is None or definition.event_definition_id not in profile.goal_event_ids:
        return definition
    if goal_cues_confirm_goal(verdict.goal_cues):
        return definition
    target = _non_goal_relabel_target(candidate, verdict, catalog, profile)
    if target is not None:
        return target
    _add_reason(candidate, GOAL_CONFIRMATION_CUES_MISSING)
    return definition


def _effective_acting_team(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    definition: EventDefinition,
    profile: SportProfile,
) -> ActingTeam:
    """The acting team of the final label.

    A ``keep`` of a conceded event legitimately names the opponent (the scorer). When the goal
    cue rule turned it into a non-conceded relabel target (a tracked goalkeeper's ``Save``), the
    final label belongs to the tracked team. Every other verdict keeps its own acting team.
    """
    cue_relabel_of_conceded = (
        verdict.verdict == VerdictKind.KEEP
        and verdict.acting_team == ACTING_TEAM_OPPONENT
        and profile.is_conceded_event(candidate.definition.event_definition_id)
        and not profile.is_conceded_event(definition.event_definition_id)
    )
    return ACTING_TEAM_TRACKED if cue_relabel_of_conceded else verdict.acting_team


def _derive_cap_color_hint(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    profile: SportProfile,
    tracked_cap_color_hint: str | None,
    *,
    actor_changed: bool,
) -> str | None:
    """Pick the cap color hint for the final definition.

    Priority: the color the verifier observed, then the profile's expected color for the
    definition, then (same actor only) the previously observed hint. A hint left over from a
    different actor is never kept.
    """
    observed = (verdict.actor_cap_color or "").strip().lower()
    if observed:
        return observed
    expected = profile.expected_actor_cap_color(
        candidate.definition.event_definition_id, tracked_cap_color_hint
    )
    if expected or actor_changed:
        return expected
    return candidate.cap_color_hint


def verifier_actor_hint(
    verdict: VerifierVerdict | GoalCauseVerdict,
    clip_start_sec: float | None,
    clip_end_sec: float | None,
) -> tuple[list[float] | None, float | None]:
    """The verdict's sanitized actor box and the absolute video time it was localized at (#213).

    A malformed box is discarded (``None``). The time is ``None`` without a valid box, without
    clip bounds, or when ``actor_time_sec`` lies outside ``[0, clip duration]``.
    """
    box = normalize_bbox(verdict.actor_bbox_normalized)
    if box is None or clip_start_sec is None or clip_end_sec is None:
        return box, None
    return box, clip_time_to_video_time(verdict.actor_time_sec, clip_start_sec, clip_end_sec)


def _apply_actor_hint(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    clip_bounds: tuple[float | None, float | None],
    *,
    actor_changed: bool,
) -> None:
    """Set the candidate's Pass 2 spatial hint from the verifier's actor box (#213).

    After an actor-changing relabel the old box points at a different player, so it is always
    replaced: by the verifier's box, or by ``None`` when that box is missing or invalid. A
    same-actor verdict only fills a missing box and never overrides a Pass 1 box.
    """
    box, time_sec = verifier_actor_hint(verdict, *clip_bounds)
    if actor_changed or (candidate.actor_bbox_normalized is None and box is not None):
        candidate.actor_bbox_normalized = box
        candidate.actor_time_sec = time_sec


def apply_event_verdict(
    candidate: Pass1EventCandidate,
    verdict: VerifierVerdict,
    catalog: Mapping[str, EventDefinition],
    profile: SportProfile,
    tracked_cap_color_hint: str | None = None,
    *,
    clip_start_sec: float | None = None,
    clip_end_sec: float | None = None,
) -> tuple[Pass1EventCandidate | None, str | None]:
    """Apply one verdict to an event candidate.

    A relabel that changes the expected actor (goalkeeper status or conceded/goal polarity, see
    :meth:`SportProfile.relabel_changes_actor`) replaces ``actor_bbox_normalized`` because the
    old box points at a different player: it takes the verifier's ``actor_bbox_normalized``
    (#213), or ``None`` when the verifier gave no valid box. Same-actor relabels keep the box so
    Pass 2 can still track the player; a candidate without a box takes the verifier's. A
    rejected relabel (``RELABEL_REJECTED``) applies no verifier box, since it was drawn for the
    rejected target.
    ``cap_color_hint`` is always re-derived for the final definition. A goal is finally checked
    against the verifier's post-goal ``goal_cues`` (see :func:`_apply_goal_cue_rule`, #212).

    Args:
        candidate: The verified Pass 1 candidate (mutated in place).
        verdict: The verifier's verdict for the candidate's clip.
        catalog: Event definitions by prompt code.
        profile: The sport profile (relabel and actor rules).
        tracked_cap_color_hint: The tracked team's cap color hint.
        clip_start_sec: Absolute video time of the clip start; with ``clip_end_sec`` it turns
            the verdict's clip-relative ``actor_time_sec`` into video time. ``None`` keeps the
            box at the candidate's own time.
        clip_end_sec: Absolute video time of the clip end.

    Returns:
        The updated candidate (mutated in place) or ``None`` when it must be dropped, plus a
        warning describing a drop.
    """
    label = f"'{candidate.definition.short_name}' at {candidate.video_time_sec}s"
    verdict = prefer_relabel_over_drop(candidate, verdict, catalog, profile)
    if verdict.verdict == VerdictKind.RETIME:
        # Events cannot be re-timed: the verdict does not confirm the event, so it fails open.
        mark_event_unverified(candidate)
        return candidate, None
    if verdict.verdict == VerdictKind.DROP:
        return None, f"Verifier dropped event {label}: {verdict.reason or 'not confirmed'}."

    definition = _resolve_relabel(candidate, verdict, catalog, profile)
    # A rejected relabel keeps the label; a box drawn for the rejected target is never applied.
    relabel_rejected = verdict.verdict == VerdictKind.RELABEL and definition is candidate.definition
    definition = _apply_goal_cue_rule(candidate, verdict, definition, catalog, profile)
    acting_team = _effective_acting_team(candidate, verdict, definition, profile)
    if acting_team == ACTING_TEAM_OPPONENT and not profile.is_conceded_event(
        definition.event_definition_id
    ):
        return None, f"Verifier dropped opponent-team event {label}."
    if not verdict.is_live_play:
        return None, f"Verifier dropped event {label}: not live play."

    actor_changed = profile.relabel_changes_actor(
        candidate.definition.event_definition_id, definition.event_definition_id
    )
    candidate.definition = definition
    if acting_team != ACTING_TEAM_UNKNOWN:
        candidate.acting_team = acting_team
    if not relabel_rejected:
        _apply_actor_hint(
            candidate, verdict, (clip_start_sec, clip_end_sec), actor_changed=actor_changed
        )
    candidate.cap_color_hint = _derive_cap_color_hint(
        candidate, verdict, profile, tracked_cap_color_hint, actor_changed=actor_changed
    )
    candidate.confidence = round(verdict.confidence, 4)
    if verdict.confidence < LOW_VERIFIER_CONFIDENCE_THRESHOLD:
        _add_reason(candidate, LOW_VERIFIER_CONFIDENCE_REASON)
    return candidate, None


@dataclass(frozen=True, slots=True)
class RetimeBounds:
    """Latest time a ``retime`` verdict may move an anchor to (forward only)."""

    latest_sec: float


RETIMED_NOTE: str = "VERIFIER_RETIMED"


def apply_anchor_verdict(
    anchor: Pass1AnchorCandidate,
    verdict: VerifierVerdict,
    retime_bounds: RetimeBounds | None = None,
    stoppage_clock_rule: StoppageClockRule | None = None,
) -> tuple[Pass1AnchorCandidate | None, str | None]:
    """Apply one verdict to an anchor (``keep``, ``drop`` or a bounded forward ``retime``).

    Only ``KEEP`` and an accepted ``RETIME`` mark the anchor as verified. ``DROP`` removes it.
    A ``RETIME`` is accepted only when ``retime_bounds`` is given (the anchor type may be
    re-timed) and the new time lies strictly after the claimed moment and at or before
    ``retime_bounds.latest_sec``; a rejected retime keeps the anchor at its time, unverified and
    flagged for review. Any other verdict (``RELABEL``) keeps the anchor unverified and flagged.

    With a ``stoppage_clock_rule`` (#211), a ``StoppageStart`` whose verified
    ``stoppage_reason`` never stops the clock is dropped whatever the verdict
    (``STOPPAGE_REASON_NOT_CLOCK_STOPPING``); a kept one takes the verified clock-stopping
    reason. A missing reason fails open and changes nothing.
    """
    if verdict.verdict == VerdictKind.DROP:
        return None, (
            f"Verifier dropped anchor {anchor.type.value} at {anchor.video_time_sec}s: "
            f"{verdict.reason or 'not confirmed'}."
        )
    if _stops_no_clock(anchor, verdict, stoppage_clock_rule):
        return None, (
            f"{STOPPAGE_REASON_NOT_CLOCK_STOPPING}: dropped {anchor.type.value} at "
            f"{anchor.video_time_sec}s; the verifier heard a "
            f"'{verdict.stoppage_reason}' whistle, which never stops the clock."
        )
    if verdict.verdict == VerdictKind.RETIME:
        return _apply_retime(anchor, verdict, retime_bounds)
    if verdict.verdict != VerdictKind.KEEP:
        mark_anchor_unverified(anchor)
        return anchor, None
    _confirm_anchor(anchor, verdict)
    if stoppage_clock_rule is not None and _is_stoppage_start_with_reason(anchor, verdict):
        anchor.stoppage_reason = verdict.stoppage_reason
    return anchor, None


def _is_stoppage_start_with_reason(anchor: Pass1AnchorCandidate, verdict: VerifierVerdict) -> bool:
    return anchor.type == TimeAnchorType.STOPPAGE_START and verdict.stoppage_reason is not None


def _stops_no_clock(
    anchor: Pass1AnchorCandidate, verdict: VerifierVerdict, rule: StoppageClockRule | None
) -> bool:
    """True when the verifier classified a ``StoppageStart`` whistle as non-clock-stopping."""
    if rule is None or not _is_stoppage_start_with_reason(anchor, verdict):
        return False
    assert verdict.stoppage_reason is not None
    return not rule.stops_clock(verdict.stoppage_reason)


def _confirm_anchor(anchor: Pass1AnchorCandidate, verdict: VerifierVerdict) -> None:
    anchor.verified = True
    anchor.confidence = round(verdict.confidence, 4)
    if verdict.confidence < LOW_VERIFIER_CONFIDENCE_THRESHOLD:
        anchor.needs_review = True


def _apply_retime(
    anchor: Pass1AnchorCandidate,
    verdict: VerifierVerdict,
    bounds: RetimeBounds | None,
) -> tuple[Pass1AnchorCandidate, str | None]:
    offset = verdict.retime_offset_sec
    claimed = anchor.video_time_sec
    target = None if offset is None else round(claimed + offset, _TIME_DECIMALS)
    if bounds is None or target is None or not claimed < target <= bounds.latest_sec:
        mark_anchor_unverified(anchor)
        anchor.add_evidence_note(f"{RETIME_REJECTED_REASON}: offset {offset}s out of bounds.")
        return anchor, (
            f"{RETIME_REJECTED_REASON}: kept {anchor.type.value} at {claimed}s; the retime "
            f"offset {offset}s is not allowed."
        )
    anchor.video_time_sec = target
    _confirm_anchor(anchor, verdict)
    anchor.add_evidence_note(f"{RETIMED_NOTE}: moved from {claimed}s to {target}s.")
    return anchor, (
        f"Verifier re-timed anchor {anchor.type.value} from {claimed}s to {target}s: "
        f"{verdict.reason or 'later restart'}."
    )


def settle_conflict_groups(
    events: Sequence[Pass1EventCandidate],
    groups: Sequence[LabelConflictGroup],
) -> tuple[list[Pass1EventCandidate], list[str]]:
    """Keep one candidate per label inside each cross-chunk conflict group after verification.

    Verification can relabel two members to the same definition; the lower-confidence duplicate
    is then removed. Members with distinct labels are left to the verifier's own decisions.
    """
    survivors = {id(event) for event in events}
    warnings: list[str] = []
    for group in groups:
        best_by_definition: dict[object, Pass1EventCandidate] = {}
        for member in group.candidates:
            if id(member) not in survivors:
                continue
            key = member.definition.event_definition_id
            current = best_by_definition.get(key)
            if current is None:
                best_by_definition[key] = member
                continue
            winner, loser = (
                (member, current) if member.confidence > current.confidence else (current, member)
            )
            best_by_definition[key] = winner
            survivors.discard(id(loser))
            warnings.append(
                f"Removed duplicate '{loser.definition.short_name}' at {loser.video_time_sec}s "
                "after settling a cross-chunk label conflict."
            )
    return [event for event in events if id(event) in survivors], warnings
