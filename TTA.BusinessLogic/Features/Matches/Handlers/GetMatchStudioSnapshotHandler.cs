using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Matches.Handlers;

/// <summary>
/// Handles retrieval of the match studio snapshot and maps database projections to response DTOs.
/// </summary>
/// <param name="repository">The match repository for data access.</param>
/// <param name="logger">The logger instance for diagnostic messages.</param>
public class GetMatchStudioSnapshotHandler(
    IMatchRepository repository,
    ILogger<GetMatchStudioSnapshotHandler> logger) : IRequestHandler<GetMatchStudioSnapshotQuery, MatchStudioSnapshotResponse>
{
    /// <summary>
    /// Fetches the snapshot projection and maps it to <see cref="MatchStudioSnapshotResponse"/>.
    /// </summary>
    /// <param name="request">The query containing the match identifier.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The match studio snapshot; the lineup of a team without lineup entries is empty.</returns>
    /// <exception cref="NotFoundException">Thrown if the match does not exist.</exception>
    public async Task<MatchStudioSnapshotResponse> Handle(GetMatchStudioSnapshotQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving studio snapshot for match {MatchId}.", request.MatchId);

        var snapshot = await repository.GetMatchStudioSnapshotAsync(request.MatchId, cancellationToken);

        if (snapshot is null)
        {
            logger.LogWarning("Studio snapshot failed: match {MatchId} was not found.", request.MatchId);
            throw new NotFoundException($"Match with ID {request.MatchId} was not found.");
        }

        var context = snapshot.Context;

        return new MatchStudioSnapshotResponse(
            context.ToMatchResponse(),
            new MatchStudioTeamsResponse(context.ToHomeTeamResponse(), context.ToGuestTeamResponse()),
            context.ToSportResponse(),
            context.ToSportConfigurationResponse(),
            snapshot.HomeLineup.ToLineupResponse(),
            snapshot.GuestLineup.ToLineupResponse(),
            snapshot.EventDefinitions.ToEventDefinitionsResponse(),
            snapshot.EventDefinitionPairs.ToEventDefinitionPairsResponse());
    }
}