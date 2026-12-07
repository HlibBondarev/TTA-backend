using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Teams.Handlers;

/// <summary>
/// Handles <see cref="GetTeamsByClubQuery"/> requests.
/// </summary>
/// <param name="clubRepository">The club repository used to verify the club exists.</param>
/// <param name="teamRepository">The team repository used to load the club teams.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetTeamsByClubHandler(
    IClubRepository clubRepository,
    ITeamRepository teamRepository,
    ILogger<GetTeamsByClubHandler> logger)
    : IRequestHandler<GetTeamsByClubQuery, IEnumerable<TeamResponse>>
{
    /// <summary>
    /// Retrieves the teams of a club.
    /// </summary>
    /// <param name="request">The query containing the club identifier.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The club teams ordered by name; an empty collection when the club has no teams.</returns>
    /// <exception cref="NotFoundException">Thrown when the club does not exist.</exception>
    public async Task<IEnumerable<TeamResponse>> Handle(GetTeamsByClubQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving teams for club {ClubId}.", request.ClubId);

        var club = await clubRepository.GetByIdAsync(request.ClubId, cancellationToken);
        if (club is null)
        {
            logger.LogWarning("Club teams retrieval failed: club {ClubId} not found.", request.ClubId);
            throw new NotFoundException($"Club with ID '{request.ClubId}' was not found.");
        }

        var teams = await teamRepository.GetByClubIdAsync(request.ClubId, cancellationToken);

        return teams.Select(t => t.ToResponse()).ToList();
    }
}
