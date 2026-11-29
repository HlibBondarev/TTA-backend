"""Per-job analysis context combining the DB snapshot, sport profile and runtime hints."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from video_analyzer.schemas.request import LineupEntry, MatchSnapshot, RuntimeHints, TeamRef
from video_analyzer.sport.events import EventDefinition
from video_analyzer.sport.profile import (
    SportProfile,
    UnsupportedSnapshotError,
    find_non_system_event_definition_ids,
    resolve_sport_profile,
)


@dataclass(frozen=True, slots=True)
class AnalysisContext:
    """Everything the pipeline needs about one match, resolved once per job."""

    snapshot: MatchSnapshot
    profile: SportProfile
    event_catalog: tuple[EventDefinition, ...]
    hints: RuntimeHints

    @property
    def tracked_team(self) -> TeamRef:
        return self.snapshot.teams.tracked

    @property
    def opponent_team(self) -> TeamRef:
        return self.snapshot.teams.opponent

    @property
    def lineup(self) -> list[LineupEntry]:
        """Tracked-team lineup (the .NET snapshot only contains the tracked team)."""
        return self.snapshot.lineup

    @property
    def tracked_side(self) -> Literal["Home", "Guest"]:
        return "Home" if self.tracked_team.id == self.snapshot.teams.home.id else "Guest"

    @property
    def opponent_side(self) -> Literal["Home", "Guest"]:
        return "Guest" if self.tracked_side == "Home" else "Home"

    @property
    def tracked_cap_color_hint(self) -> str | None:
        return self.hints.tracked_cap_color_hint


def ensure_system_snapshot(snapshot: MatchSnapshot) -> SportProfile:
    """Validate that the snapshot only references the system catalog of a supported sport.

    Defense in depth alongside .NET, which already serves system definitions only: the analyzer
    also accepts snapshots from API callers and local files.

    Args:
        snapshot: Parsed match snapshot.

    Returns:
        The sport profile resolved from ``sport.id``.

    Raises:
        UnsupportedSnapshotError: When ``sport.id`` has no profile or any
            ``eventDefinitions[*].id`` is not a system definition of that sport.
    """
    profile = resolve_sport_profile(snapshot.sport.id)
    offending = find_non_system_event_definition_ids(
        profile, [item.id for item in snapshot.event_definitions]
    )
    if offending:
        raise UnsupportedSnapshotError(
            f"eventDefinitions contain non-system definitions for sport.id {snapshot.sport.id}: "
            f"{', '.join(str(item) for item in offending)}."
        )
    return profile


def build_analysis_context(
    snapshot: MatchSnapshot,
    hints: RuntimeHints | None = None,
    profile: SportProfile | None = None,
) -> AnalysisContext:
    """Validate the snapshot catalog and resolve the sport profile and event catalog.

    Args:
        snapshot: Parsed match snapshot.
        hints: Optional runtime cap-color hints.
        profile: Explicit profile override (tests use :class:`DefaultProfile`); the snapshot is
            validated against its ``sport.id`` profile either way.

    Raises:
        UnsupportedSnapshotError: See :func:`ensure_system_snapshot`.
    """
    system_profile = ensure_system_snapshot(snapshot)
    resolved = profile or system_profile
    return AnalysisContext(
        snapshot=snapshot,
        profile=resolved,
        event_catalog=tuple(resolved.build_event_catalog(snapshot.event_definitions)),
        hints=hints or RuntimeHints(),
    )
