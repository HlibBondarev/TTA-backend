"""Recovery of goal stoppages whose restart nobody reported (#285).

A stoppage without an end is dropped, because it would turn the rest of the period into dead time.
But the whistle after a goal is what tells a real goal from a false one, so such a stoppage gets an
estimated end instead. If the protocol knows no goal there, the aligner removes both again.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise

from video_analyzer.pass1.dead_time_filter import DEFAULT_STOPPAGE_GRACE_SEC
from video_analyzer.pass1.models import Pass1AnchorCandidate
from video_analyzer.schemas.draft import TimeAnchorType
from video_analyzer.sport.profile import GoalStoppageRules, SportProfile, StoppageReason

GOAL_STOPPAGE_END_INFERRED = "GOAL_STOPPAGE_END_INFERRED"
"""Evidence of a stoppage end that was estimated for a goal."""

DEFAULT_GOAL_WINDOW = GoalStoppageRules(pre_sec=1.0, post_sec=5.0, drop_confidence=1.0)

_INFERRED_END_CONFIDENCE = 0.5
# An estimated end stays this far before whatever shows that play goes on.
_GAP_SEC = 0.5
_TIME_DECIMALS = 3


def is_goal_whistle(start_sec: float, goal_sec: float, window: GoalStoppageRules) -> bool:
    """Tell whether play stopped right after a goal."""
    return -window.pre_sec <= start_sec - goal_sec <= window.post_sec


@dataclass(frozen=True, slots=True)
class SeenPlay:
    """What tells in one period whether play was stopped for a goal and when it went on.

    Attributes:
        goals_sec: Times of the reported goals.
        live_sec: Times of all other actions that only happen while play goes on.
        end_sec: End of the period.
    """

    goals_sec: Sequence[float]
    live_sec: Sequence[float]
    end_sec: float


class GoalStoppageRecovery:
    """Closes the goal stoppages of a match that lost their end."""

    def __init__(self, profile: SportProfile) -> None:
        self._window = profile.goal_stoppage_rules or DEFAULT_GOAL_WINDOW
        self._usual_sec = profile.inferred_stoppage_sec
        self._shortest_sec = profile.min_stoppage_sec

    def recover(
        self,
        stoppages: Sequence[Pass1AnchorCandidate],
        unpaired: Iterable[Pass1AnchorCandidate],
        play: SeenPlay,
    ) -> tuple[list[Pass1AnchorCandidate], list[str]]:
        """Add the goal stoppages that have no end to the complete stoppages of a period.

        Args:
            stoppages: Alternating starts and ends in time order.
            unpaired: Starts without an end.
            play: What else was seen in the period.

        Returns:
            All stoppages, still alternating and in time order, and a warning per recovered one.
        """
        complete = list(stoppages)
        waiting = [s for s in unpaired if self._stopped_for_goal(s, play.goals_sec)]
        warnings: list[str] = []
        for start in sorted(waiting, key=lambda s: s.video_time_sec):
            if _is_inside_stoppage(start.video_time_sec, complete):
                continue
            end_sec = self._end_of(start.video_time_sec, complete, waiting, play)
            if end_sec is None:
                continue
            complete += [start, _inferred_end(start, end_sec)]
            complete.sort(key=lambda anchor: anchor.video_time_sec)
            warnings.append(
                f"{GOAL_STOPPAGE_END_INFERRED}: kept the goal stoppage at "
                f"{start.video_time_sec}s (period {start.period_number}), whose restart was not "
                f"reported; its end was estimated at {end_sec}s and flagged for review."
            )
        return complete, warnings

    def _stopped_for_goal(self, start: Pass1AnchorCandidate, goals_sec: Iterable[float]) -> bool:
        return start.stoppage_reason == StoppageReason.GOAL or any(
            is_goal_whistle(start.video_time_sec, goal_sec, self._window) for goal_sec in goals_sec
        )

    def _end_of(
        self,
        start_sec: float,
        stoppages: Iterable[Pass1AnchorCandidate],
        waiting: Iterable[Pass1AnchorCandidate],
        play: SeenPlay,
    ) -> float | None:
        """Return when play probably went on; ``None`` if there is no room for a stoppage."""
        # Until then another goal or whistle may be a late report of the same one.
        next_goal_sec = start_sec + self._window.min_goal_stoppage_sec
        goals = [*play.goals_sec, *(anchor.video_time_sec for anchor in waiting)]
        # Any other action proves that play goes on, or it would be lost as dead time.
        next_play_sec = start_sec + DEFAULT_STOPPAGE_GRACE_SEC
        goes_on_sec = min(
            [
                play.end_sec,
                *(a.video_time_sec for a in stoppages if a.video_time_sec > start_sec),
                *(goal_sec for goal_sec in goals if goal_sec > next_goal_sec),
                *(live_sec for live_sec in play.live_sec if live_sec >= next_play_sec),
            ]
        )
        latest_sec = goes_on_sec - _GAP_SEC
        end_sec = round(min(start_sec + self._usual_sec, latest_sec), _TIME_DECIMALS)
        # The period may end before play goes on; only the refinement of the anchors drops those.
        is_cut_off = goes_on_sec == play.end_sec
        is_long_enough = is_cut_off or end_sec - start_sec >= self._shortest_sec
        return end_sec if end_sec > start_sec and is_long_enough else None


def cut_off_whistles(short_stoppages: Iterable[Pass1AnchorCandidate]) -> list[float]:
    """Return the times of the goal whistles after which the period ended before play went on.

    Args:
        short_stoppages: Starts and ends that were dropped as too short for a stoppage.
    """
    ordered = sorted(short_stoppages, key=lambda anchor: anchor.video_time_sec)
    return [
        start.video_time_sec
        for start, end in pairwise(ordered)
        if start.type == TimeAnchorType.STOPPAGE_START
        and (end.evidence or "").startswith(GOAL_STOPPAGE_END_INFERRED)
    ]


def _is_inside_stoppage(time_sec: float, stoppages: Sequence[Pass1AnchorCandidate]) -> bool:
    """Tell whether play stands still already; the stoppages alternate and are in time order."""
    earlier = [anchor for anchor in stoppages if anchor.video_time_sec <= time_sec]
    return bool(earlier) and earlier[-1].type == TimeAnchorType.STOPPAGE_START


def _inferred_end(start: Pass1AnchorCandidate, end_sec: float) -> Pass1AnchorCandidate:
    return Pass1AnchorCandidate(
        video_time_sec=end_sec,
        period_number=start.period_number,
        type=TimeAnchorType.STOPPAGE_END,
        confidence=_INFERRED_END_CONFIDENCE,
        needs_review=True,
        evidence=(
            f"{GOAL_STOPPAGE_END_INFERRED}: no restart was reported after the goal stoppage at "
            f"{start.video_time_sec}s."
        ),
    )
