"""Post-verification near-duplicate suppression with orientation-aware zones (#203).

Pass 1 deduplication merges only events from different chunks with the same definition and
compatible hints, so the same action re-detected inside one chunk, or reported once with a
relative zone (``opponent_goal_area``) and once with an absolute one (``right_goal_area``),
survives verification twice. This step runs on the verified events, after the goal-stoppage
cross-check and before goal back-tracking and goal linking:

* two verified events of the same definition within the profile window are one action;
* a cross-definition pair collapses only when the sport profile lists it (for water polo any two
  of ``Shot on Goal`` / ``Missed Shot`` / ``Shot Blocked``, and ``Save`` / ``Steal`` only inside
  one Pass 1 label-conflict group and a much shorter window); every other pair is kept;
* relative zones are resolved through the side the tracked team defends in the event's period:
  ``opponent_goal_*`` is the attacked goal and ``tracked_goal_*`` the defended one. Events at
  different goals never merge;
* the event with the higher verifier confidence is kept, then the earlier one.

Every removal is reported as a ``DUPLICATE_SUPPRESSED`` warning naming the kept event's id.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import product

from video_analyzer.pass1.models import LabelConflictGroup, Pass1EventCandidate
from video_analyzer.sport.profile import DuplicateSuppressionRules, ExpectedGoal, SportProfile
from video_analyzer.verifier.models import GOAL_CAUSE_BACKTRACKED_REASON, UNVERIFIED_REASON

DUPLICATE_SUPPRESSED: str = "DUPLICATE_SUPPRESSED"
# Created by goal back-tracking (#182), which runs after this step: never part of it.
_EXCLUDED_REASONS: frozenset[str] = frozenset({UNVERIFIED_REASON, GOAL_CAUSE_BACKTRACKED_REASON})
_WINDOW_EPSILON_SEC: float = 1e-6
_ATTACKED_ZONE_TOKEN: str = "opponent_goal"
_DEFENDED_ZONE_TOKEN: str = "tracked_goal"
_ATTACKED: ExpectedGoal = "attacked"
_DEFENDED: ExpectedGoal = "defended"
_UNRESOLVED_PREFIX: str = "unresolved:"

EventPairCheck = Callable[[Pass1EventCandidate, Pass1EventCandidate], bool]
"""Answers a question about two events; their order does not matter."""


@dataclass(frozen=True, slots=True)
class SuppressedDuplicate:
    """One removed near-duplicate and the event kept in its place."""

    removed: Pass1EventCandidate
    kept: Pass1EventCandidate

    def warning(self) -> str:
        """The ``DUPLICATE_SUPPRESSED`` diagnostic of this removal."""
        removed, kept = self.removed, self.kept
        return (
            f"{DUPLICATE_SUPPRESSED}: removed '{removed.definition.short_name}' at "
            f"{removed.video_time_sec}s (confidence {removed.confidence:.2f}); kept "
            f"'{kept.definition.short_name}' at {kept.video_time_sec}s (confidence "
            f"{kept.confidence:.2f}, id {kept.event_id})."
        )


@dataclass(slots=True)
class DuplicateSuppression:
    """Events left after the suppression, in input order, and what was removed."""

    events: list[Pass1EventCandidate]
    suppressed: list[SuppressedDuplicate] = field(default_factory=list)

    @property
    def removed(self) -> list[Pass1EventCandidate]:
        return [item.removed for item in self.suppressed]

    @property
    def warnings(self) -> list[str]:
        return [item.warning() for item in self.suppressed]


def suppress_duplicates(
    events: Sequence[Pass1EventCandidate],
    conflict_groups: Sequence[LabelConflictGroup],
    profile: SportProfile,
    are_separate: EventPairCheck | None = None,
) -> DuplicateSuppression:
    """Remove verified near-duplicates from ``events`` (the input is not modified).

    Candidate pairs are settled closest first, so in a chain of three detections the two nearest
    collapse before the survivor is compared with the third. A merged group keeps the first known
    goal side of its members, so a chain can never join events at opposite goals, and a merge
    happens only when every member of both groups is a duplicate of the survivor under the rules
    and no two members are known to be separate. Every record names the group's final survivor as
    the kept event.

    Args:
        events: Verified events; ``UNVERIFIED`` and back-tracked events are never touched.
        conflict_groups: Pass 1 label-conflict groups (cross-chunk, different labels).
        profile: Supplies the windows and the collapsible definition pairs.
        are_separate: Tells which events are known to be two actions, however close they are.

    Returns:
        The kept events in input order and one record per removed event.
    """
    rules = profile.duplicate_suppression_rules
    if rules is None:
        return DuplicateSuppression(events=list(events))
    group_of = _conflict_group_index(conflict_groups)
    is_separate = are_separate or _is_never_separate

    def is_duplicate(first: Pass1EventCandidate, second: Pass1EventCandidate) -> bool:
        return not is_separate(first, second) and _is_duplicate(first, second, rules, group_of)

    eligible = sorted(
        (event for event in events if _is_eligible(event)), key=lambda e: e.video_time_sec
    )
    longest = rules.longest_window_sec + _WINDOW_EPSILON_SEC
    pairs = sorted(_duplicate_pairs(eligible, longest, is_duplicate), key=_pair_order)
    removed = _settle_pairs(pairs, eligible, is_duplicate, is_separate)
    return DuplicateSuppression(
        events=[event for event in events if id(event) not in removed],
        suppressed=_final_records(removed),
    )


def _settle_pairs(
    pairs: Sequence[tuple[Pass1EventCandidate, Pass1EventCandidate]],
    events: Sequence[Pass1EventCandidate],
    is_duplicate: EventPairCheck,
    is_separate: EventPairCheck,
) -> dict[int, SuppressedDuplicate]:
    """Merge the pairs in order; a merge that would break a group's side or rules is skipped."""
    group_sides = {id(event): goal_side_key(event) for event in events}
    absorbed: dict[int, list[Pass1EventCandidate]] = {}
    removed: dict[int, SuppressedDuplicate] = {}
    for first, second in pairs:
        if id(first) in removed or id(second) in removed:
            continue
        left, right = group_sides[id(first)], group_sides[id(second)]
        if left is not None and right is not None and left != right:
            continue
        kept, loser = _rank(first, second)
        kept_members, lost = absorbed.get(id(kept), []), [loser, *absorbed.get(id(loser), ())]
        members = [*lost, *kept_members]
        if not all(is_duplicate(member, kept) for member in members):
            continue
        # The survivor may lie between two actions without being separate from either of them.
        if any(is_separate(one, other) for one, other in product(lost, kept_members)):
            continue
        group_sides[id(kept)] = left if left is not None else right
        absorbed[id(kept)] = members
        removed[id(loser)] = SuppressedDuplicate(removed=loser, kept=kept)
    return removed


def _is_never_separate(_first: Pass1EventCandidate, _second: Pass1EventCandidate) -> bool:
    return False


def _final_records(removed: Mapping[int, SuppressedDuplicate]) -> list[SuppressedDuplicate]:
    """Records in time order, each naming the surviving event its group was merged into."""
    records: list[SuppressedDuplicate] = []
    for item in removed.values():
        kept = item.kept
        while id(kept) in removed:
            kept = removed[id(kept)].kept
        records.append(SuppressedDuplicate(removed=item.removed, kept=kept))
    return sorted(records, key=lambda record: record.removed.video_time_sec)


def _is_eligible(event: Pass1EventCandidate) -> bool:
    return not _EXCLUDED_REASONS.intersection(event.review_reasons)


def _conflict_group_index(groups: Sequence[LabelConflictGroup]) -> dict[int, int]:
    """``id()`` of every conflict-group member mapped to its group's index."""
    return {id(member): index for index, group in enumerate(groups) for member in group.candidates}


def _duplicate_pairs(
    ordered: Sequence[Pass1EventCandidate],
    longest_sec: float,
    is_duplicate: EventPairCheck,
) -> Iterator[tuple[Pass1EventCandidate, Pass1EventCandidate]]:
    """Every pair of time-ordered events, not further apart than this, that is one action."""
    for index, first in enumerate(ordered):
        for second in ordered[index + 1 :]:
            if second.video_time_sec - first.video_time_sec > longest_sec:
                break
            if is_duplicate(first, second):
                yield first, second


def _is_duplicate(
    first: Pass1EventCandidate,
    second: Pass1EventCandidate,
    rules: DuplicateSuppressionRules,
    group_of: Mapping[int, int],
) -> bool:
    group = group_of.get(id(first))
    window = rules.window_sec(
        first.definition.event_definition_id,
        second.definition.event_definition_id,
        same_conflict_group=group is not None and group == group_of.get(id(second)),
    )
    if window is None:
        return False
    gap = abs(second.video_time_sec - first.video_time_sec)
    return gap <= window + _WINDOW_EPSILON_SEC and sides_compatible(first, second)


def sides_compatible(first: Pass1EventCandidate, second: Pass1EventCandidate) -> bool:
    """False when the two events provably happened at different goals.

    A relative zone whose period side is unresolved only matches the same relative zone.
    """
    left, right = goal_side_key(first), goal_side_key(second)
    return left is None or right is None or left == right


def goal_side_key(event: Pass1EventCandidate) -> str | None:
    """The absolute goal (``left``/``right``) an event happened at, as far as it is known.

    The reported ``goal_side`` or an absolute zone wins; a relative zone is resolved through the
    side the tracked team defends in the event's period. An unresolved relative zone returns a
    tagged key (``unresolved:attacked``); ``None`` means the event names no goal at all.
    """
    observed = event.observed_goal_side()
    if observed is not None:
        return observed
    goal = _relative_goal(event.pool_zone_hint)
    if goal is None:
        return None
    defended = event.orientation_defended_side
    if defended is None:
        return f"{_UNRESOLVED_PREFIX}{goal}"
    return defended if goal == _DEFENDED else event.effective_attack_direction()


def _relative_goal(pool_zone_hint: str | None) -> ExpectedGoal | None:
    zone = (pool_zone_hint or "").casefold()
    if _ATTACKED_ZONE_TOKEN in zone:
        return _ATTACKED
    if _DEFENDED_ZONE_TOKEN in zone:
        return _DEFENDED
    return None


def _pair_order(pair: tuple[Pass1EventCandidate, Pass1EventCandidate]) -> tuple[float, float]:
    first, second = pair
    return second.video_time_sec - first.video_time_sec, first.video_time_sec


def _rank(
    first: Pass1EventCandidate, second: Pass1EventCandidate
) -> tuple[Pass1EventCandidate, Pass1EventCandidate]:
    """``(kept, removed)``: the higher verifier confidence wins, then the earlier event.

    ``first`` is never later than ``second``, so it also wins a complete tie.
    """
    if second.confidence > first.confidence or (
        second.confidence == first.confidence and second.video_time_sec < first.video_time_sec
    ):
        return second, first
    return first, second
