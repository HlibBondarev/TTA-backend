using TTA.Common.Exceptions;
using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.TimeAnchors;

/// <summary>
/// Business rules guarding the team perspective (<c>TeamId</c>) of time anchors.
/// Time anchors are scoped by <c>(MatchId, TeamId)</c>, so every anchor must belong to a team participating in its match.
/// </summary>
public static class TimeAnchorTeamScopeGuard
{
    /// <summary>
    /// Determines whether the specified team participates in the match as the home or guest team.
    /// </summary>
    /// <param name="match">The match to inspect.</param>
    /// <param name="teamId">The identifier of the team to check.</param>
    /// <returns><c>true</c> if the team is the home or guest team of the match; otherwise, <c>false</c>.</returns>
    public static bool IsParticipant(this Match match, Guid teamId)
        => teamId == match.HomeTeamId || teamId == match.GuestTeamId;

    /// <summary>
    /// Ensures that every team perspective referenced by the given time anchors participates in the match.
    /// </summary>
    /// <param name="match">The match the anchors are recorded for.</param>
    /// <param name="anchors">The time anchors to validate.</param>
    /// <exception cref="ConflictException">Thrown when an anchor references a team that does not participate in the match.</exception>
    public static void EnsureTeamsParticipate(Match match, IEnumerable<TimeAnchor> anchors)
    {
        var nonParticipatingAnchor = anchors.FirstOrDefault(a => !match.IsParticipant(a.TeamId));
        if (nonParticipatingAnchor != null)
        {
            throw new ConflictException(
                $"Time anchors reference team {nonParticipatingAnchor.TeamId} that does not participate in match {match.Id}.");
        }
    }
}
