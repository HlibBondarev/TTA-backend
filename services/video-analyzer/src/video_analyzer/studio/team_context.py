"""The match as one team sees it, in the form that the single-team pipeline works with."""

from __future__ import annotations

from collections.abc import Mapping

from video_analyzer.schemas.request import (
    MatchSnapshot,
    MatchStudioSnapshot,
    RuntimeHints,
    TeamsSnapshot,
)
from video_analyzer.sport.context import AnalysisContext, build_analysis_context
from video_analyzer.studio.draft_models import StudioAnalysisDraft, StudioCapColors
from video_analyzer.studio.errors import StudioDraftOutdatedError
from video_analyzer.studio.pass1_dual import analysed_sides
from video_analyzer.studio.project_models import StudioProject
from video_analyzer.studio.protocol_models import HOME, TeamSide, opposite_color

_OUTDATED = (
    "The teams or the events of the match changed after the analysis; analyze the project again."
)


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
            event_definition_pairs=snapshot.event_definition_pairs,
        ),
        RuntimeHints(tracked_cap_color_hint=color, opponent_cap_color_hint=opposite_color(color)),
    )


def contexts_of_draft(
    project: StudioProject, draft: StudioAnalysisDraft
) -> Mapping[TeamSide, AnalysisContext]:
    """Return the views of the teams of a draft, as long as the project still has them.

    Raises:
        StudioDraftOutdatedError: See :func:`require_same_match`.
    """
    require_same_match(project, draft)
    return {
        side: team_context(project.studio_snapshot, side, draft.cap_colors)
        for side in analysed_sides(project)
    }


def require_same_match(project: StudioProject, draft: StudioAnalysisDraft) -> None:
    """Refuse a draft whose teams, team mode or events the project does not have any more.

    Raises:
        StudioDraftOutdatedError: The draft does not fit the project; only a new analysis helps.
    """
    teams = project.studio_snapshot.teams
    setup = (teams.home.id, teams.guest.id, project.mode, project.single_team_side)
    analysed = (draft.home_team_id, draft.guest_team_id, draft.mode, draft.single_team_side)
    known = {definition.id for definition in project.studio_snapshot.event_definitions}
    used = {event.event_definition_id for event in draft.events}
    if setup != analysed or not used <= known:
        raise StudioDraftOutdatedError(_OUTDATED)
