"""The match as one team sees it, in the form that the single-team pipeline works with."""

from __future__ import annotations

from video_analyzer.schemas.request import (
    MatchSnapshot,
    MatchStudioSnapshot,
    RuntimeHints,
    TeamsSnapshot,
)
from video_analyzer.sport.context import AnalysisContext, build_analysis_context
from video_analyzer.studio.draft_models import StudioCapColors
from video_analyzer.studio.protocol_models import HOME, TeamSide, opposite_color


def team_context(
    snapshot: MatchStudioSnapshot, side: TeamSide, colors: StudioCapColors
) -> AnalysisContext:
    """Return the view of one team.

    Args:
        snapshot: Match data of both teams.
        side: Team whose events and players are of interest.
        colors: Cap colors of the teams.
    """
    is_home = side == HOME
    home, guest = snapshot.teams.home, snapshot.teams.guest
    color = colors.color_of(side)
    return build_analysis_context(
        MatchSnapshot(
            match=snapshot.match,
            teams=TeamsSnapshot(
                home=home,
                guest=guest,
                tracked=home if is_home else guest,
                opponent=guest if is_home else home,
            ),
            sport=snapshot.sport,
            sport_configuration=snapshot.sport_configuration,
            lineup=snapshot.home_lineup if is_home else snapshot.guest_lineup,
            event_definitions=snapshot.event_definitions,
        ),
        RuntimeHints(tracked_cap_color_hint=color, opponent_cap_color_hint=opposite_color(color)),
    )
