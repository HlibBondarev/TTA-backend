"""Checks with the goals of the protocol which team defends which goal.

The protocol knows who scored, and the video shows at which end of the pool. That is better
evidence than the line-ups at the swim-offs, and it also reveals a mistake of the user.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Sequence

from video_analyzer.pass1.models import GoalSide
from video_analyzer.pipeline.orientation import (
    MatchOrientation,
    OrientationSource,
    PeriodSideObservation,
    opposite_side,
)
from video_analyzer.sport.profile import SportProfile
from video_analyzer.studio.aligned_match import PlacedRow
from video_analyzer.studio.pass1_dual import PhysicalTimeline
from video_analyzer.studio.protocol_models import WHITE, ProtocolActionCode

ORIENTATION_CORRECTED = "ORIENTATION_CORRECTED"
"""Diagnostic for goals of the teams that the protocol disproved."""

# Some goals are taken for another row at first, so a narrow majority says nothing.
_MIN_LEAD = 3


def check_orientation(
    timeline: PhysicalTimeline,
    place_rows: Callable[[], Sequence[PlacedRow]],
    profile: SportProfile,
) -> list[str]:
    """Let the goals of the protocol correct the goals that the teams are thought to defend.

    Args:
        timeline: Everything seen in the video; its actions get the teams that fit the result.
        place_rows: Places the rows of the protocol on the timeline as it is.
        profile: Supplies the rule for changing ends.

    Returns:
        A warning if the goals of the teams were believed to be the other way round.
    """
    given = timeline.orientation
    # What is checked here must not influence which goal belongs to which row.
    timeline.orient(MatchOrientation.unresolved(profile.ends_swap_after_period), profile)
    found = _orientation_of(place_rows(), profile.ends_swap_after_period)
    is_new = found.is_resolved and found.period1_defended_side != given.period1_defended_side
    timeline.orient(found if is_new else given, profile)
    if not is_new or not given.is_resolved:
        return []
    is_hint = given.source == OrientationSource.RUNTIME_HINT
    origin = "period1HomeDefendedSide says" if is_hint else "the line-ups at the swim-offs suggest"
    return [
        f"{ORIENTATION_CORRECTED}: the goals of the protocol show that the team with the white "
        f"caps defends the {found.period1_defended_side} goal in period 1, and not the "
        f"{given.period1_defended_side} one as {origin}."
    ]


def _orientation_of(
    rows: Iterable[PlacedRow], ends_swap_after_period: int | None
) -> MatchOrientation:
    """Return the orientation that clearly most goals fit; unresolved if there is none."""
    votes: Counter[GoalSide] = Counter()
    for placed in rows:
        side = _defended_by_white(placed)
        if side is not None:
            observation = PeriodSideObservation(placed.row.period_number, side)
            votes[observation.period1_side(ends_swap_after_period)] += 1
    lead = votes["left"] - votes["right"]
    if abs(lead) < _MIN_LEAD:
        return MatchOrientation.unresolved(ends_swap_after_period)
    return MatchOrientation(
        period1_defended_side="left" if lead > 0 else "right",
        ends_swap_after_period=ends_swap_after_period,
        source=OrientationSource.PROTOCOL_GOALS,
        confidence=abs(lead) / votes.total(),
    )


def _defended_by_white(placed: PlacedRow) -> GoalSide | None:
    """Return the goal that white defends when a goal of the protocol falls, if it was seen."""
    row, event = placed.row, placed.event
    if row.action_code != ProtocolActionCode.GOAL or row.cap_color is None or event is None:
        return None
    goal_side = event.candidate.goal_side
    if goal_side is None or row.cap_color != WHITE:
        return goal_side
    return opposite_side(goal_side)
