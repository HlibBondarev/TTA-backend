using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Features.Matches.Handlers;

/// <summary>
/// Handles retrieval of the match analysis snapshot and maps database projections to response DTOs.
/// </summary>
/// <param name="repository">The match repository for data access.</param>
/// <param name="logger">The logger instance for diagnostic messages.</param>
public class GetMatchAnalysisSnapshotHandler(
    IMatchRepository repository,
    ILogger<GetMatchAnalysisSnapshotHandler> logger) : IRequestHandler<GetMatchAnalysisSnapshotQuery, MatchAnalysisSnapshotResponse>
{
    /// <summary>
    /// Fetches the snapshot projection and maps it to <see cref="MatchAnalysisSnapshotResponse"/>.
    /// </summary>
    /// <param name="request">The query containing the match and tracked team identifiers.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The match analysis snapshot; the lineup is empty when the tracked team has no lineup entries.</returns>
    /// <exception cref="NotFoundException">Thrown if the match does not exist or the team does not participate in it.</exception>
    public async Task<MatchAnalysisSnapshotResponse> Handle(GetMatchAnalysisSnapshotQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving analysis snapshot for match {MatchId} and team {TeamId}.", request.MatchId, request.TeamId);

        var snapshot = await repository.GetMatchAnalysisSnapshotAsync(request.MatchId, request.TeamId, cancellationToken);

        if (snapshot is null)
        {
            logger.LogWarning("Match {MatchId} was not found or team {TeamId} does not participate in it.", request.MatchId, request.TeamId);
            throw new NotFoundException($"Match with ID {request.MatchId} was not found or team {request.TeamId} does not participate in it.");
        }

        return MapSnapshot(snapshot, request.TeamId);
    }

    private static MatchAnalysisSnapshotResponse MapSnapshot(MatchAnalysisSnapshotProjection snapshot, Guid trackedTeamId)
    {
        var context = snapshot.Context;

        return new MatchAnalysisSnapshotResponse(
            context.ToMatchResponse(),
            MapTeams(context, trackedTeamId),
            context.ToSportResponse(),
            context.ToSportConfigurationResponse(),
            snapshot.Lineup.ToLineupResponse(),
            snapshot.EventDefinitions.ToEventDefinitionsResponse(),
            snapshot.EventDefinitionPairs.ToEventDefinitionPairsResponse());
    }

    private static MatchAnalysisTeamsResponse MapTeams(MatchAnalysisContextProjection context, Guid trackedTeamId)
    {
        var home = context.ToHomeTeamResponse();
        var guest = context.ToGuestTeamResponse();
        var isTrackedHome = context.HomeTeamId == trackedTeamId;

        return new MatchAnalysisTeamsResponse(
            home,
            guest,
            Tracked: isTrackedHome ? home : guest,
            Opponent: isTrackedHome ? guest : home);
    }
}
