"""Goal-stoppage cross-check: a goal whose own stoppage the verifier rejected is not trusted (#181).

Every real goal stops play: the goal whistle starts a stoppage that ends with the centre restart.
When the verifier rejects the stoppage start or end that belongs to a goal (typically because
"play is live" at that moment), the goal itself is contradicted. The goal is then dropped, or only
sent to review when the rejection is weak (below the profile's drop confidence). Reason:
``GOAL_WITHOUT_STOPPAGE``. A ``StoppageStart`` the verifier kept but heard as a whistle that never
stops the clock (#211) is rejected too, because the verifier step removed it.

The check is pure: it works on the verifier's anchor judgements (live pipeline) or on judgements
rebuilt from a draft (offline replay), so both apply exactly the same rule.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from video_analyzer.pass1.models import Pass1EventCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import (
    GoalStoppageRules,
    SportProfile,
    StoppageClockRule,
    StoppageReason,
)
from video_analyzer.verifier.models import (
    GOAL_WITHOUT_STOPPAGE_REASON,
    VerdictKind,
    VerdictRecord,
    VerdictStatus,
)

_STOPPAGE_TYPES: frozenset[TimeAnchorType] = frozenset(
    {TimeAnchorType.STOPPAGE_START, TimeAnchorType.STOPPAGE_END}
)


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
    hide the goal's own confirmed or unjudged stoppage start later in the window.
    """
    starts = [
        index
        for index, judgement in enumerate(ordered)
        if judgement.anchor_type == TimeAnchorType.STOPPAGE_START
        and goal_sec - rules.pre_sec <= judgement.video_time_sec <= goal_sec + rules.post_sec
    ]
    if not starts:
        return []
    own = next((index for index in starts if not ordered[index].rejected), starts[0])
    return [ordered[own], *_paired_end(ordered[own + 1 :])]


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
        goal.needs_review = True
        if GOAL_WITHOUT_STOPPAGE_REASON not in goal.review_reasons:
            goal.review_reasons.append(GOAL_WITHOUT_STOPPAGE_REASON)
    return GoalStoppageDecision(goal=goal, rejected=rejection, dropped=dropped)
