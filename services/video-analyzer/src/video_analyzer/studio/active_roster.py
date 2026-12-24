"""Who was in the water at a moment of the match.

A player is in the water while one of the player's presences covers the moment, unless the player
is serving an exclusion or has been disqualified. An exclusion ends early when the other team
scores or when the team of the player wins the ball. A team without any presence in a period is
taken as a whole. What is recorded about a moment only counts for later moments.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from video_analyzer.schemas.draft import DraftPlayerPresence
from video_analyzer.schemas.request import LineupEntry
from video_analyzer.studio.draft_models import StudioDraftEvent
from video_analyzer.studio.match_clock import PeriodClock
from video_analyzer.studio.protocol_models import GUEST, HOME, TeamSide

Lineups = Mapping[TeamSide, Sequence[LineupEntry]]


class PlayerStatus(StrEnum):
    """Whether a player can take part in an event."""

    ACTIVE = "active"
    ON_BENCH = "on_bench"
    EXCLUDED = "excluded"
    DISQUALIFIED = "disqualified"


@dataclass(frozen=True, slots=True)
class MatchMoment:
    """When something happened.

    Attributes:
        period_number: Period of the match.
        order: Timestamp that orders all events of the match.
        video_time_sec: Time in the review video, if it shows the moment.
        clean_sec: Elapsed clean time of the period, if the protocol tells it.
    """

    period_number: int
    order: datetime
    video_time_sec: float | None = None
    clean_sec: float | None = None

    @classmethod
    def of(cls, event: StudioDraftEvent) -> MatchMoment:
        """Return the moment of a draft event."""
        return cls(
            period_number=event.period_number,
            order=event.event_timestamp,
            video_time_sec=event.video_time_sec,
            clean_sec=event.normalized_match_time_sec,
        )


@dataclass(frozen=True, slots=True)
class _Exclusion:
    """When a player was excluded and how much play time the player misses at most."""

    start: MatchMoment
    duration_sec: float


class ActiveRoster:
    """The players in the water, given everything that was recorded about earlier moments."""

    def __init__(
        self,
        lineups: Lineups,
        presences: Iterable[DraftPlayerPresence],
        clocks: Mapping[int, PeriodClock],
        exclusion_sec: float,
        max_personal_fouls: int | None,
    ) -> None:
        """Start before the match.

        Args:
            lineups: Players of both teams; a team that is not analysed may be empty.
            presences: Times of the players in the water. Presences of unknown players are kept
                in :attr:`unknown_presences` and otherwise ignored.
            clocks: Play time of every recorded period.
            exclusion_sec: Play time that an excluded player misses, unless the exclusion has a
                duration of its own.
            max_personal_fouls: Number of personal fouls that ends the match for a player;
                ``None`` if the rules of the match have no such limit.
        """
        self._lineups = lineups
        self._clocks = clocks
        self._exclusion_sec = exclusion_sec
        self._max_personal_fouls = max_personal_fouls
        sides = {entry.id: side for side, lineup in lineups.items() for entry in lineup}
        self._presences: dict[tuple[UUID, int], list[DraftPlayerPresence]] = defaultdict(list)
        self._recorded: set[tuple[TeamSide, int]] = set()
        self.unknown_presences: list[UUID] = []
        for presence in presences:
            side = sides.get(presence.match_lineup_id)
            if side is None:
                self.unknown_presences.append(presence.match_lineup_id)
            else:
                self._presences[presence.match_lineup_id, presence.period_number].append(presence)
                self._recorded.add((side, presence.period_number))
        self._exclusions: dict[UUID, list[_Exclusion]] = defaultdict(list)
        self._fouls: Counter[UUID] = Counter()
        self._disqualified: dict[UUID, datetime] = {}
        self._goals: dict[TeamSide, list[MatchMoment]] = {HOME: [], GUEST: []}
        self._ball_wins: dict[TeamSide, list[MatchMoment]] = {HOME: [], GUEST: []}

    # ------------------------------------------------------------- questions

    def players(self, side: TeamSide, moment: MatchMoment) -> list[LineupEntry]:
        """Return the players of a team who are in the water, in lineup order."""
        return [
            entry
            for entry in self._lineups[side]
            if self.status(side, entry.id, moment) == PlayerStatus.ACTIVE
        ]

    def eligible(self, side: TeamSide, moment: MatchMoment) -> list[LineupEntry]:
        """Return the players of a team who may still play, in the water or not."""
        return [entry for entry in self._lineups[side] if not self._is_out(entry.id, moment)]

    def status(self, side: TeamSide, lineup_id: UUID, moment: MatchMoment) -> PlayerStatus:
        """Tell whether a player can take part in an event at a moment."""
        if self._is_out(lineup_id, moment):
            return PlayerStatus.DISQUALIFIED
        if any(self._serves(side, item, moment) for item in self._exclusions[lineup_id]):
            return PlayerStatus.EXCLUDED
        if self._is_on_bench(side, lineup_id, moment):
            return PlayerStatus.ON_BENCH
        return PlayerStatus.ACTIVE

    def _is_out(self, lineup_id: UUID, moment: MatchMoment) -> bool:
        disqualified_at = self._disqualified.get(lineup_id)
        return disqualified_at is not None and disqualified_at < moment.order

    def _is_on_bench(self, side: TeamSide, lineup_id: UUID, moment: MatchMoment) -> bool:
        time_sec, period = moment.video_time_sec, moment.period_number
        if time_sec is None or (side, period) not in self._recorded:
            return False
        return not any(
            presence.time_in_video_sec <= time_sec <= presence.time_out_video_sec
            for presence in self._presences.get((lineup_id, period), ())
        )

    def _serves(self, side: TeamSide, exclusion: _Exclusion, moment: MatchMoment) -> bool:
        """Tell whether an exclusion of a player of this team still lasts."""
        start = exclusion.start
        if start.period_number != moment.period_number or start.order >= moment.order:
            return False
        if self._is_released(side, start, moment):
            return False
        served = self._play_between(start, moment)
        return served is not None and served < exclusion.duration_sec

    def _is_released(self, side: TeamSide, start: MatchMoment, moment: MatchMoment) -> bool:
        """Tell whether the team got its excluded player back before the time was served.

        A goal of the other team counts from the moment of the exclusion on. The team has to win
        the ball after it: a change of possession at that very moment belongs to the play that
        led to the exclusion.
        """
        opponent = GUEST if side == HOME else HOME
        if any(start.order <= goal.order < moment.order for goal in self._goals[opponent]):
            return True
        return any(
            win.period_number == start.period_number and start.order < win.order < moment.order
            for win in self._ball_wins[side]
        )

    def _play_between(self, first: MatchMoment, second: MatchMoment) -> float | None:
        """Return the play time between two moments of a period; ``None`` if it is not known."""
        if first.clean_sec is not None and second.clean_sec is not None:
            return second.clean_sec - first.clean_sec
        clock = self._clocks.get(first.period_number)
        if clock is None or first.video_time_sec is None or second.video_time_sec is None:
            return None
        return clock.active_between(first.video_time_sec, second.video_time_sec)

    # ------------------------------------------------------------- records

    def exclude(
        self, lineup_id: UUID, moment: MatchMoment, duration_sec: float | None = None
    ) -> None:
        """Record that a player was excluded for a while.

        Args:
            lineup_id: The excluded player.
            moment: When the player was excluded.
            duration_sec: Play time that the player misses; ``None`` for the usual one.
        """
        duration = self._exclusion_sec if duration_sec is None else duration_sec
        self._exclusions[lineup_id].append(_Exclusion(moment, duration))

    def add_personal_foul(self, lineup_id: UUID, moment: MatchMoment) -> None:
        """Record a personal foul, in match order; the last allowed one disqualifies."""
        self._fouls[lineup_id] += 1
        limit = self._max_personal_fouls
        if limit is not None and self._fouls[lineup_id] >= limit:
            self.disqualify(lineup_id, moment)

    def disqualify(self, lineup_id: UUID, moment: MatchMoment) -> None:
        """Record that a player may not return to the match."""
        self._disqualified.setdefault(lineup_id, moment.order)

    def add_goal(self, side: TeamSide, moment: MatchMoment) -> None:
        """Record a goal of a team."""
        self._goals[side].append(moment)

    def add_possession_change(self, beneficiary_side: TeamSide, moment: MatchMoment) -> None:
        """Record that a team won the ball, which ends the exclusions of its players."""
        self._ball_wins[beneficiary_side].append(moment)
