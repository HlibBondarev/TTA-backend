using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Teams.Handlers;

/// <summary>
/// Handles <see cref="GetTeamsQuery"/> requests.
/// </summary>
/// <param name="repository">The team repository.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetTeamsHandler(
    ITeamRepository repository,
    ILogger<GetTeamsHandler> logger)
    : IRequestHandler<GetTeamsQuery, IEnumerable<TeamResponse>>
{
    /// <summary>
    /// Retrieves the team catalog.
    /// </summary>
    /// <param name="request">The query containing the optional sport filter.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The matching teams ordered by name; an empty collection when none match.</returns>
    public async Task<IEnumerable<TeamResponse>> Handle(GetTeamsQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving teams (SportId: {SportId}).", request.SportId);

        var teams = await repository.GetAllAsync(request.SportId, cancellationToken);

        return teams.Select(t => t.ToResponse()).ToList();
    }
}
