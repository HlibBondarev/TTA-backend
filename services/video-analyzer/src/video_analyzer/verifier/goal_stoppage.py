"""Goal-stoppage cross-check: a goal whose own stoppage the verifier rejected is not trusted (#181).

Every real goal stops play: the goal whistle starts a stoppage that ends with the centre restart.
When the verifier rejects the stoppage start or end that belongs to a goal (typically because
"play is live" at that moment), the goal itself is contradicted. The goal is then dropped, or only
sent to review when the rejection is weak (below the profile's drop confidence). Reason:
``GOAL_WITHOUT_STOPPAGE``. A ``StoppageStart`` the verifier kept but heard as a whistle that never
stops the clock (#211) is rejected too, because the verifier step removed it.

The check is pure: it works on the verifier's anchor judgements (live pipeline) or on judgements
rebuilt from a draft (offline replay), so both apply exactly the same rule.

The reverse direction is the rejected-goal cascade (#212): a goal the verifier dropped or
relabeled to a non-goal never stopped play, so its own ``goal``-reason stoppage pair is removed
too (``REJECTED_GOAL_STOPPAGE_DROPPED``). A stoppage with any other reason, or one that also
belongs to a surviving goal, is always kept.

Both run on the verifier's answers, before the anchor refinement drops implausibly short stoppages.
:func:`reconcile_post_refinement_goals` therefore checks the goals once more against the refined
anchors (#233) and against the shortest plausible goal stoppage (#236), and
:func:`check_final_score` compares the detected goals with an optional known final score.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from video_analyzer.pass1.models import Pass1AnchorCandidate, Pass1EventCandidate
from video_analyzer.pass1.stoppage_plausibility import STOPPAGE_TOO_SHORT
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.schemas.request import FinalScoreHint
from video_analyzer.sport.ids import EventDefinitionId
from video_analyzer.sport.profile import (
    GoalStoppageRules,
    SportProfile,
    StoppageClockRule,
    StoppageReason,
)
from video_analyzer.verifier.models import (
    FINAL_SCORE_MISMATCH_REASON,
    GOAL_WITHOUT_STOPPAGE_REASON,
    REJECTED_GOAL_STOPPAGE_DROPPED,
    SHORT_GOAL_STOPPAGE_REASON,
    VerdictKind,
    VerdictRecord,
    VerdictStatus,
)

_STOPPAGE_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END}
)
_TIME_DECIMALS: int = 3
_END_NOT_CONFIRMED: str = "but a stoppage end was not confirmed by the verifier"


@dataclass(frozen=True, slots=True)
class StoppageJudgement:
    """The verifier's judgement of one submitted stoppage anchor.

    Attributes:
        anchor_type: ``StoppageStart`` or ``StoppageEnd``.
        video_time_sec: Time the anchor was submitted at (before any retime).
        rejected: True when the verifier dropped the anchor.
        confidence: Verifier confidence of the judgement.
        judged: False for a submitted anchor without a verdict (missing or skipped). It never
            rejects a goal but still delimits stoppages, so pairing never crosses it.
        never_stops_clock: True for a ``StoppageStart`` the verifier heard as a whistle that
            never stops the clock (#211). Such a whistle starts no stoppage, so it is no
            pairing barrier: the end of the stoppage it sits in still pairs with that
            stoppage's start.
    """

    anchor_type: TimeAnchorType
    video_time_sec: float
    rejected: bool
    confidence: float
    judged: bool = True
    never_stops_clock: bool = False


@dataclass(frozen=True, slots=True)
class GoalStoppageDecision:
    """What the cross-check did to one goal."""

    goal: Pass1EventCandidate
    rejected: StoppageJudgement
    dropped: bool


@dataclass(slots=True)
class GoalStoppageCheck:
    """Events after the cross-check plus every decision taken."""

    events: list[Pass1EventCandidate]
    decisions: list[GoalStoppageDecision] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def dropped(self) -> list[Pass1EventCandidate]:
        return [decision.goal for decision in self.decisions if decision.dropped]

    @property
    def flagged(self) -> list[Pass1EventCandidate]:
        return [decision.goal for decision in self.decisions if not decision.dropped]


def is_stoppage_reason_rejected(
    anchor_type: TimeAnchorType,
    stoppage_reason: StoppageReason | str | None,
    stoppage_clock_rule: StoppageClockRule | None,
) -> bool:
    """True when the verifier heard a ``StoppageStart`` whistle that never stops the clock.

    Such a start is dropped whatever its verdict (#211), so it rejects its goal like a ``drop``.
    Fails open without a rule or a reason.
    """
    if anchor_type != TimeAnchorType.STOPPAGE_START or stoppage_clock_rule is None:
        return False
    if stoppage_reason is None:
        return False
    return not stoppage_clock_rule.stops_clock(StoppageReason(stoppage_reason))


def judgements_from_records(
    records: Sequence[VerdictRecord], stoppage_clock_rule: StoppageClockRule | None = None
) -> list[StoppageJudgement]:
    """Stoppage judgements of every submitted stoppage anchor.

    Anchors without a verdict (missing or skipped) are kept as unjudged pairing barriers. A
    judged anchor is rejected by a ``drop`` verdict or, with ``stoppage_clock_rule``, by a
    non-clock-stopping ``stoppage_reason`` (see :func:`is_stoppage_reason_rejected`).
    """
    judgements: list[StoppageJudgement] = []
    for record in records:
        anchor_type = _stoppage_type(record.label) if record.is_anchor else None
        if anchor_type is None:
            continue
        judged = (
            record.status == VerdictStatus.VERDICT
            and record.verdict is not None
            and record.confidence is not None
        )
        never_stops_clock = is_stoppage_reason_rejected(
            anchor_type, record.stoppage_reason, stoppage_clock_rule
        )
        judgements.append(
            stoppage_judgement(
                anchor_type,
                record.video_time_sec,
                rejected=record.verdict == VerdictKind.DROP or never_stops_clock,
                confidence=record.confidence if judged else None,
                never_stops_clock=never_stops_clock,
            )
        )
    return judgements


def stoppage_judgement(
    anchor_type: TimeAnchorType,
    video_time_sec: float,
    *,
    rejected: bool,
    confidence: float | None,
    never_stops_clock: bool = False,
) -> StoppageJudgement:
    """A judgement, or an unjudged barrier when ``confidence`` is ``None`` (never rejecting)."""
    if confidence is None:
        return StoppageJudgement(anchor_type, video_time_sec, False, 0.0, judged=False)
    return StoppageJudgement(
        anchor_type, video_time_sec, rejected, confidence, never_stops_clock=never_stops_clock
    )


def _stoppage_type(label: str) -> TimeAnchorType | None:
    try:
        anchor_type = TimeAnchorType(label)
    except ValueError:
        return None
    return anchor_type if anchor_type in _STOPPAGE_TYPES else None


def cross_check_goal_stoppages(
    events: Sequence[Pass1EventCandidate],
    judgements: Sequence[StoppageJudgement],
    profile: SportProfile,
) -> GoalStoppageCheck:
    """Drop or flag goals whose own stoppage start or end the verifier rejected.

    A goal's own stoppage starts with the first ``StoppageStart`` within
    ``[goal - pre_sec, goal + post_sec]`` that the verifier did not reject (a rejected start
    owns the goal only when no other start is in that window) and ends with the next judged
    ``StoppageEnd`` before any other ``StoppageStart``. Goals without a judged stoppage are left
    untouched. Input order is preserved and the check is idempotent.
    """
    rules = profile.goal_stoppage_rules
    result = GoalStoppageCheck(events=list(events))
    if rules is None or not judgements:
        return result
    ordered = sorted(judgements, key=lambda j: (j.video_time_sec, j.anchor_type.value))
    for event in events:
        if event.definition.event_definition_id not in profile.goal_event_ids:
            continue
        rejection = _strongest_rejection(_own_stoppage(event.video_time_sec, ordered, rules))
        if rejection is not None:
            result.decisions.append(_decide(event, rejection, rules, result.warnings))
    dropped = {id(goal) for goal in result.dropped}
    result.events = [event for event in result.events if id(event) not in dropped]
    return result


def _own_stoppage(
    goal_sec: float, ordered: Sequence[StoppageJudgement], rules: GoalStoppageRules
) -> list[StoppageJudgement]:
    """The goal's stoppage start and (when judged) its end, in time order.

    A rejected start right before the goal (for example an exclusion whistle, #211) must not
    hide the goal's own confirmed or unjudged stoppage start later in the window. A stoppage
    whose paired end comes before the goal ended before it, so it never owns the goal.
    """
    starts = [
        index
        for index, judgement in enumerate(ordered)
        if judgement.anchor_type == TimeAnchorType.STOPPAGE_START
        and goal_sec - rules.pre_sec <= judgement.video_time_sec <= goal_sec + rules.post_sec
        and not _ended_before(ordered, index, goal_sec)
    ]
    if not starts:
        return []
    own = next((index for index in starts if not ordered[index].rejected), starts[0])
    return [ordered[own], *_paired_end(ordered[own + 1 :])]


def _ended_before(ordered: Sequence[StoppageJudgement], start: int, goal_sec: float) -> bool:
    """True when the stoppage opened at ``ordered[start]`` ends strictly before ``goal_sec``."""
    end = _paired_end(ordered[start + 1 :])
    return bool(end) and end[0].video_time_sec < goal_sec


def _paired_end(following: Sequence[StoppageJudgement]) -> list[StoppageJudgement]:
    """The next ``StoppageEnd`` before any other start that can open a stoppage.

    A start whose whistle never stops the clock is skipped: it opens no stoppage of its own.
    """
    for judgement in following:
        if judgement.anchor_type == TimeAnchorType.STOPPAGE_START:
            if judgement.never_stops_clock:
                continue
            return []
        if judgement.anchor_type == TimeAnchorType.STOPPAGE_END:
            return [judgement]
    return []


def _strongest_rejection(stoppage: Sequence[StoppageJudgement]) -> StoppageJudgement | None:
    rejected = [judgement for judgement in stoppage if judgement.judged and judgement.rejected]
    return max(rejected, key=lambda j: j.confidence, default=None)


def _decide(
    goal: Pass1EventCandidate,
    rejection: StoppageJudgement,
    rules: GoalStoppageRules,
    warnings: list[str],
) -> GoalStoppageDecision:
    dropped = rejection.confidence >= rules.drop_confidence
    action = "dropped" if dropped else "flagged for review"
    warnings.append(
        f"{GOAL_WITHOUT_STOPPAGE_REASON}: {action} goal '{goal.definition.short_name}' at "
        f"{goal.video_time_sec}s; the verifier rejected its {rejection.anchor_type.value} at "
        f"{rejection.video_time_sec}s (confidence {rejection.confidence:.2f})."
    )
    if not dropped:
        _flag_goal(goal, GOAL_WITHOUT_STOPPAGE_REASON)
    return GoalStoppageDecision(goal=goal, rejected=rejection, dropped=dropped)


# ----------------------------------------------------------------------------- rejected goals


@dataclass(slots=True)
class RejectedGoalCascade:
    """Anchors after the rejected-goal cascade plus the anchors it removed (#212)."""

    anchors: list[Pass1AnchorCandidate]
    removed: list[Pass1AnchorCandidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def is_rejected_goal(record: VerdictRecord, goal_event_ids: Collection[EventDefinitionId]) -> bool:
    """True for a submitted goal event that was dropped or relabeled to a non-goal.

    A polarity relabel (``Goal`` <-> ``Goal Conceded``) is still a goal and is not rejected.
    """
    if record.is_anchor or record.event_definition_id not in goal_event_ids:
        return False
    if not record.survived:
        return True
    final = record.final_event_definition_id
    return final is not None and final not in goal_event_ids


def cascade_rejected_goal_stoppages(
    records: Sequence[VerdictRecord],
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    profile: SportProfile,
) -> RejectedGoalCascade:
    """Remove the own ``goal``-reason stoppage pair of every rejected goal (#212).

    A rejected goal (see :func:`is_rejected_goal`) owns the first ``StoppageStart`` within
    ``[goal - pre_sec, goal + post_sec]`` whose stoppage does not end before the goal. That
    start is removed only when its ``stoppage_reason`` is ``goal`` and it is not also within that
    window of a surviving goal in ``events``; its directly paired ``StoppageEnd`` goes with it.
    Stoppages with any other reason or none, and ends that were already unpaired, are never
    touched. Input order is preserved.

    Args:
        records: Verdict records of the verification (events and anchors).
        events: Events that survived verification and the goal-stoppage cross-check.
        anchors: Anchors that survived verification.
        profile: Sport profile; without goal-stoppage rules nothing changes.

    Returns:
        The remaining anchors, the removed anchors and one warning per removed anchor.
    """
    rules = profile.goal_stoppage_rules
    result = RejectedGoalCascade(anchors=list(anchors))
    if rules is None:
        return result
    goal_ids = profile.goal_event_ids
    rejected = sorted(r.video_time_sec for r in records if is_rejected_goal(r, goal_ids))
    surviving = [e.video_time_sec for e in events if e.definition.event_definition_id in goal_ids]
    starts = sorted(
        (a for a in anchors if a.type == TimeAnchorType.STOPPAGE_START),
        key=lambda anchor: anchor.video_time_sec,
    )
    ends = paired_stoppage_ends(anchors)
    dropped: dict[int, Pass1AnchorCandidate] = {}
    for goal_sec in rejected:
        start = _own_start(goal_sec, starts, ends, rules)
        if start is None or id(start) in dropped:
            continue
        if _may_drop(start, surviving, rules):
            dropped[id(start)] = start
            result.warnings.append(_rejected_goal_stoppage_warning(start, goal_sec))
    if dropped:
        _remove_with_paired_ends(result, dropped, ends)
    return result


def _in_window(goal_sec: float, time_sec: float, rules: GoalStoppageRules) -> bool:
    return goal_sec - rules.pre_sec <= time_sec <= goal_sec + rules.post_sec


def paired_stoppage_ends(
    anchors: Sequence[Pass1AnchorCandidate],
) -> dict[int, Pass1AnchorCandidate]:
    """Map ``id()`` of each ``StoppageStart`` to the ``StoppageEnd`` that closes it.

    Per period and in time order, an end closes the latest open start; a start followed by
    another start before any end stays unpaired, as does an end without an open start.
    """
    by_period: dict[int, list[Pass1AnchorCandidate]] = defaultdict(list)
    for anchor in anchors:
        if anchor.type in _STOPPAGE_TYPES:
            by_period[anchor.period_number].append(anchor)
    pairs: dict[int, Pass1AnchorCandidate] = {}
    for period_anchors in by_period.values():
        open_start: Pass1AnchorCandidate | None = None
        for anchor in sorted(period_anchors, key=lambda a: (a.video_time_sec, a.type.value)):
            if anchor.type == TimeAnchorType.STOPPAGE_START:
                open_start = anchor
            elif open_start is not None:
                pairs[id(open_start)] = anchor
                open_start = None
    return pairs


def _own_start(
    goal_sec: float,
    starts: Sequence[Pass1AnchorCandidate],
    ends: Mapping[int, Pass1AnchorCandidate],
    rules: GoalStoppageRules,
) -> Pass1AnchorCandidate | None:
    """First start in the goal window whose stoppage does not end before the goal."""
    return next(
        (
            start
            for start in starts
            if _in_window(goal_sec, start.video_time_sec, rules)
            and not _anchor_ended_before(start, ends, goal_sec)
        ),
        None,
    )


def _anchor_ended_before(
    start: Pass1AnchorCandidate, ends: Mapping[int, Pass1AnchorCandidate], goal_sec: float
) -> bool:
    end = ends.get(id(start))
    return end is not None and end.video_time_sec < goal_sec


def _may_drop(
    start: Pass1AnchorCandidate, surviving_goals: Sequence[float], rules: GoalStoppageRules
) -> bool:
    """Reason guard and surviving-goal guard of the cascade."""
    if start.stoppage_reason != StoppageReason.GOAL:
        return False
    return not any(_in_window(goal, start.video_time_sec, rules) for goal in surviving_goals)


def _remove_with_paired_ends(
    result: RejectedGoalCascade,
    dropped: Mapping[int, Pass1AnchorCandidate],
    ends: Mapping[int, Pass1AnchorCandidate],
) -> None:
    """Remove the dropped starts together with their directly paired ends.

    Pairs are taken before any start is removed, so a dropped start's end can never close an
    earlier unpaired start instead; an end that was already unpaired is left alone.
    """
    paired = [ends[key] for key in dropped if key in ends]
    removed_ids = set(dropped) | {id(end) for end in paired}
    result.anchors = [anchor for anchor in result.anchors if id(anchor) not in removed_ids]
    result.removed = [*dropped.values(), *paired]
    result.warnings.extend(
        _dropped_warning(end, "paired with a removed goal stoppage") for end in paired
    )


def _rejected_goal_stoppage_warning(start: Pass1AnchorCandidate, goal_sec: float) -> str:
    return _dropped_warning(
        start,
        f"(stoppage_reason `{StoppageReason.GOAL.value}`) of the rejected goal at {goal_sec}s",
    )


def _dropped_warning(anchor: Pass1AnchorCandidate, context: str) -> str:
    return (
        f"{REJECTED_GOAL_STOPPAGE_DROPPED}: dropped {anchor.type.value} at "
        f"{anchor.video_time_sec}s {context}."
    )


# ----------------------------------------------------------------------------- post-refinement


@dataclass(frozen=True, slots=True)
class PostRefinementGoalDecision:
    """What the post-refinement check did to one goal.

    Attributes:
        goal: The goal that was dropped or sent to review.
        dropped: True when the goal was removed.
        reason: ``STOPPAGE_TOO_SHORT`` (its stoppage was dropped by the anchor refinement),
            ``SHORT_GOAL_STOPPAGE`` or ``GOAL_WITHOUT_STOPPAGE``.
        warning: Draft warning explaining the decision.
        short_starts: Surviving ``StoppageStart`` anchors below the minimum goal stoppage that
            were the only backing of a dropped goal.
    """

    goal: Pass1EventCandidate
    dropped: bool
    reason: str
    warning: str
    short_starts: tuple[Pass1AnchorCandidate, ...] = ()


@dataclass(slots=True)
class PostRefinementGoalCheck:
    """Events and anchors after the post-refinement check plus every decision taken."""

    events: list[Pass1EventCandidate]
    anchors: list[Pass1AnchorCandidate]
    decisions: list[PostRefinementGoalDecision] = field(default_factory=list)
    removed_anchors: list[Pass1AnchorCandidate] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def dropped(self) -> list[Pass1EventCandidate]:
        return [decision.goal for decision in self.decisions if decision.dropped]

    @property
    def flagged(self) -> list[Pass1EventCandidate]:
        return [decision.goal for decision in self.decisions if not decision.dropped]


@dataclass(frozen=True, slots=True)
class _Stoppages:
    """``StoppageStart`` anchors in time order and the ``StoppageEnd`` closing each of them."""

    starts: tuple[Pass1AnchorCandidate, ...]
    ends: Mapping[int, Pass1AnchorCandidate]

    @classmethod
    def of(cls, anchors: Sequence[Pass1AnchorCandidate]) -> _Stoppages:
        starts = [anchor for anchor in anchors if anchor.type == TimeAnchorType.STOPPAGE_START]
        starts.sort(key=lambda anchor: anchor.video_time_sec)
        return cls(tuple(starts), paired_stoppage_ends(anchors))

    def of_goal(
        self, goal: Pass1EventCandidate, rules: GoalStoppageRules
    ) -> list[Pass1AnchorCandidate]:
        """Starts in the goal window of the same period that do not end before the goal."""
        goal_sec = goal.video_time_sec
        return [
            start
            for start in self.starts
            if start.period_number == goal.period_number
            and _in_window(goal_sec, start.video_time_sec, rules)
            and not _anchor_ended_before(start, self.ends, goal_sec)
        ]

    def duration_sec(self, start: Pass1AnchorCandidate) -> float:
        """Length of the stoppage opened by ``start``; infinite while it is left open."""
        end = self.ends.get(id(start))
        if end is None:
            return math.inf
        return round(end.video_time_sec - start.video_time_sec, _TIME_DECIMALS)

    def ends_confirmed(self, starts: Sequence[Pass1AnchorCandidate]) -> bool:
        """True when the verifier confirmed the end of every stoppage in ``starts``.

        A stoppage without an end is judged by its start.
        """
        return all(self.ends.get(id(start), start).verified for start in starts)


@dataclass(frozen=True, slots=True)
class _GoalBacking:
    """Everything that can back a goal after the anchor refinement."""

    rules: GoalStoppageRules
    surviving: _Stoppages
    refined_away: _Stoppages
    period_ends: tuple[Pass1AnchorCandidate, ...]
    has_stoppages: bool

    def ends_period(self, goal: Pass1EventCandidate) -> bool:
        """True for a buzzer-beater: the period's end is what stopped play after the goal."""
        return any(
            end.period_number == goal.period_number
            and _in_window(goal.video_time_sec, end.video_time_sec, self.rules)
            for end in self.period_ends
        )


def reconcile_post_refinement_goals(
    events: Sequence[Pass1EventCandidate],
    anchors: Sequence[Pass1AnchorCandidate],
    dropped_stoppage_anchors: Sequence[Pass1AnchorCandidate],
    profile: SportProfile,
) -> PostRefinementGoalCheck:
    """Check every goal against the stoppages left after the anchor refinement (#233, #236).

    The verifier cross-check runs before the refinement, so it can neither see a stoppage the
    refinement dropped nor judge how long a goal stoppage lasted. In the goal window
    ``[goal - pre_sec, goal + post_sec]`` of the goal's own period, the first match decides:

    1. A ``PeriodEnd`` keeps the goal untouched (buzzer-beater).
    2. The longest surviving stoppage that does not end before the goal keeps it untouched when
       it is open or lasts at least ``suspect_goal_stoppage_sec``, sends it to review from
       ``min_goal_stoppage_sec`` on (``SHORT_GOAL_STOPPAGE``), and drops it below that.
    3. A stoppage the refinement dropped (``STOPPAGE_TOO_SHORT``) drops the goal.
    4. With no stoppage at all, Pass 1 may simply have missed the anchor: the goal is only sent
       to review (``GOAL_WITHOUT_STOPPAGE``), and only when the match has any stoppage anchor.

    Rules 2 and 3 drop a goal only when the verifier confirmed the end of every stoppage in the
    goal window, surviving or dropped by the refinement. Pass 1 often places an end too early and
    the verifier re-times it, so an unverified end (verifier disabled, skipped or failed open) only
    sends the goal to review.

    A goal dropped by rule 2 takes its own ``goal``-reason stoppage pair with it, unless the
    stoppage also belongs to a surviving goal (as in :func:`cascade_rejected_goal_stoppages`).
    Input order is preserved; goals sent to review are flagged in place.

    Args:
        events: Events with their final period numbers.
        anchors: Anchors that survived the refinement.
        dropped_stoppage_anchors: Stoppage anchors the refinement dropped as too short.
        profile: Sport profile; without goal-stoppage rules nothing changes.

    Returns:
        The remaining events and anchors, the decisions and one warning per change.
    """
    result = PostRefinementGoalCheck(events=list(events), anchors=list(anchors))
    rules = profile.goal_stoppage_rules
    if rules is None:
        return result
    backing = _GoalBacking(
        rules=rules,
        surviving=_Stoppages.of(anchors),
        refined_away=_Stoppages.of(dropped_stoppage_anchors),
        period_ends=tuple(a for a in anchors if a.type == TimeAnchorType.PERIOD_END),
        has_stoppages=any(a.type in _STOPPAGE_TYPES for a in [*anchors, *dropped_stoppage_anchors]),
    )
    for goal in _goals(events, profile):
        decision = _judge_backing(goal, backing)
        if decision is None:
            continue
        result.decisions.append(decision)
        result.warnings.append(decision.warning)
        if not decision.dropped:
            _flag_goal(goal, decision.reason)
    dropped = {id(goal) for goal in result.dropped}
    result.events = [event for event in result.events if id(event) not in dropped]
    _cascade_short_goal_stoppages(result, backing, profile)
    return result


def _goals(
    events: Sequence[Pass1EventCandidate], profile: SportProfile
) -> list[Pass1EventCandidate]:
    goal_ids = profile.goal_event_ids
    return [event for event in events if event.definition.event_definition_id in goal_ids]


def _judge_backing(
    goal: Pass1EventCandidate, backing: _GoalBacking
) -> PostRefinementGoalDecision | None:
    """The decision for one goal, or ``None`` when it is properly backed (or cannot be judged)."""
    if backing.ends_period(goal):
        return None
    surviving = backing.surviving.of_goal(goal, backing.rules)
    if surviving:
        return _judge_duration(goal, surviving, backing)
    refined_away = backing.refined_away.of_goal(goal, backing.rules)
    if refined_away:
        return _judge_refined_away(goal, refined_away, backing)
    if not backing.has_stoppages:
        return None
    return _review_decision(
        goal,
        GOAL_WITHOUT_STOPPAGE_REASON,
        f"no stoppage or period end was found from {backing.rules.pre_sec}s before to "
        f"{backing.rules.post_sec}s after it",
    )


def _judge_refined_away(
    goal: Pass1EventCandidate, starts: Sequence[Pass1AnchorCandidate], backing: _GoalBacking
) -> PostRefinementGoalDecision:
    """Judge a goal whose every stoppage was dropped by the anchor refinement."""
    removed = (
        f"its only stoppage at {starts[0].video_time_sec}s was removed as {STOPPAGE_TOO_SHORT}"
    )
    if not backing.refined_away.ends_confirmed(starts):
        return _review_decision(
            goal, GOAL_WITHOUT_STOPPAGE_REASON, f"{removed}, {_END_NOT_CONFIRMED}"
        )
    return PostRefinementGoalDecision(
        goal=goal,
        dropped=True,
        reason=STOPPAGE_TOO_SHORT,
        warning=f"{_dropped_goal_prefix(goal)}; {removed}.",
    )


def _judge_duration(
    goal: Pass1EventCandidate, starts: Sequence[Pass1AnchorCandidate], backing: _GoalBacking
) -> PostRefinementGoalDecision | None:
    """Judge a goal by the longest of its surviving stoppages."""
    rules = backing.rules
    longest = max(starts, key=backing.surviving.duration_sec)
    duration = backing.surviving.duration_sec(longest)
    trusted_sec = rules.suspect_goal_stoppage_sec or rules.min_goal_stoppage_sec
    if duration >= trusted_sec:
        return None
    lasted = f"its stoppage at {longest.video_time_sec}s lasted {duration}s"
    if duration >= rules.min_goal_stoppage_sec:
        return _review_decision(goal, SHORT_GOAL_STOPPAGE_REASON, f"{lasted}, under {trusted_sec}s")
    too_short = f"{lasted}, under the {rules.min_goal_stoppage_sec}s minimum"
    refined_away = backing.refined_away.of_goal(goal, rules)
    if not (
        backing.surviving.ends_confirmed(starts)
        and backing.refined_away.ends_confirmed(refined_away)
    ):
        return _review_decision(
            goal, SHORT_GOAL_STOPPAGE_REASON, f"{too_short}, {_END_NOT_CONFIRMED}"
        )
    return PostRefinementGoalDecision(
        goal=goal,
        dropped=True,
        reason=SHORT_GOAL_STOPPAGE_REASON,
        warning=f"{_dropped_goal_prefix(goal)}; {SHORT_GOAL_STOPPAGE_REASON}: {too_short}.",
        short_starts=tuple(starts),
    )


def _review_decision(
    goal: Pass1EventCandidate, reason: str, detail: str
) -> PostRefinementGoalDecision:
    """Keep ``goal`` but send it to review with ``reason``."""
    return PostRefinementGoalDecision(
        goal=goal,
        dropped=False,
        reason=reason,
        warning=f"{_flagged_goal_prefix(reason, goal)}; {detail}.",
    )


def _dropped_goal_prefix(goal: Pass1EventCandidate) -> str:
    """Warning start shared by every dropped goal (the clip-budget replay counts them by it)."""
    return (
        f"{GOAL_WITHOUT_STOPPAGE_REASON}: dropped goal '{goal.definition.short_name}' at "
        f"{goal.video_time_sec}s"
    )


def _flagged_goal_prefix(reason: str, goal: Pass1EventCandidate) -> str:
    return (
        f"{reason}: flagged for review goal '{goal.definition.short_name}' at "
        f"{goal.video_time_sec}s"
    )


def _flag_goal(goal: Pass1EventCandidate, reason: str) -> None:
    """Send ``goal`` to review with ``reason`` (added once)."""
    goal.needs_review = True
    if reason not in goal.review_reasons:
        goal.review_reasons.append(reason)


def _cascade_short_goal_stoppages(
    result: PostRefinementGoalCheck, backing: _GoalBacking, profile: SportProfile
) -> None:
    """Remove the ``goal``-reason stoppage pairs that only backed goals dropped as too short."""
    surviving = [goal.video_time_sec for goal in _goals(result.events, profile)]
    cascade = RejectedGoalCascade(anchors=result.anchors)
    dropped: dict[int, Pass1AnchorCandidate] = {}
    for decision in result.decisions:
        for start in decision.short_starts:
            if id(start) not in dropped and _may_drop(start, surviving, backing.rules):
                dropped[id(start)] = start
                cascade.warnings.append(
                    _rejected_goal_stoppage_warning(start, decision.goal.video_time_sec)
                )
    if not dropped:
        return
    _remove_with_paired_ends(cascade, dropped, backing.surviving.ends)
    result.anchors = cascade.anchors
    result.removed_anchors = cascade.removed
    result.warnings.extend(cascade.warnings)


# ----------------------------------------------------------------------------- final score


def check_final_score(
    events: Sequence[Pass1EventCandidate], final_score: FinalScoreHint, profile: SportProfile
) -> list[str]:
    """Compare the detected goals with the known final score (#236).

    The score is only a review gate: it says that a team has too many goals, never which one is
    false, so no goal is dropped. When a team has more goals than ``final_score`` allows, all of
    its goals are flagged ``FINAL_SCORE_MISMATCH`` in place. That reason is removed from every
    other goal, so checking a corrected score leaves no stale one; ``needs_review`` is never
    cleared, because something else may have set it. Goal polarities must be final.

    Args:
        events: Events with their final definitions.
        final_score: Known final score of the match.
        profile: Sport profile; one without goal definitions cannot be compared.

    Returns:
        One ``FINAL_SCORE_MISMATCH`` warning when the scores differ, else nothing.
    """
    if not profile.goal_event_ids:
        return []
    goals = _goals(events, profile)
    tracked = [goal for goal in goals if _is_tracked_goal(goal, profile) is True]
    opponent = [goal for goal in goals if _is_tracked_goal(goal, profile) is False]
    excess: list[Pass1EventCandidate] = []
    if len(tracked) > final_score.tracked:
        excess += tracked
    if len(opponent) > final_score.opponent:
        excess += opponent
    flagged = {id(goal) for goal in excess}
    for goal in goals:
        if id(goal) in flagged:
            _flag_goal(goal, FINAL_SCORE_MISMATCH_REASON)
        elif FINAL_SCORE_MISMATCH_REASON in goal.review_reasons:
            goal.review_reasons.remove(FINAL_SCORE_MISMATCH_REASON)
    if (len(tracked), len(opponent)) == (final_score.tracked, final_score.opponent):
        return []
    return [
        f"{FINAL_SCORE_MISMATCH_REASON}: detected {len(tracked)}-{len(opponent)} "
        f"(tracked-opponent), expected {final_score.tracked}-{final_score.opponent}; "
        f"flagged {len(excess)} goal(s) for review."
    ]


def _is_tracked_goal(goal: Pass1EventCandidate, profile: SportProfile) -> bool | None:
    return profile.event_polarity(goal.definition.event_definition_id)
