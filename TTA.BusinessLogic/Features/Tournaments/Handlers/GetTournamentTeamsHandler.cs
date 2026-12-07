using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Tournaments.Handlers;

/// <summary>
/// Handles <see cref="GetTournamentTeamsQuery"/> requests.
/// </summary>
/// <param name="tournamentRepository">The tournament repository used to verify the tournament exists.</param>
/// <param name="teamRepository">The team repository used to load the registered teams.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetTournamentTeamsHandler(
    ITournamentRepository tournamentRepository,
    ITeamRepository teamRepository,
    ILogger<GetTournamentTeamsHandler> logger)
    : IRequestHandler<GetTournamentTeamsQuery, IEnumerable<TeamResponse>>
{
    /// <summary>
    /// Retrieves the teams registered in the rosters of a tournament.
    /// </summary>
    /// <param name="request">The query containing the tournament identifier.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The registered teams; an empty collection when the tournament has no rosters.</returns>
    /// <exception cref="NotFoundException">Thrown when the tournament does not exist.</exception>
    public async Task<IEnumerable<TeamResponse>> Handle(GetTournamentTeamsQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving teams for tournament {TournamentId}.", request.TournamentId);

        var tournament = await tournamentRepository.GetByIdAsync(request.TournamentId, cancellationToken);
        if (tournament is null)
        {
            logger.LogWarning("Tournament teams retrieval failed: tournament {TournamentId} not found.", request.TournamentId);
            throw new NotFoundException($"Tournament with ID '{request.TournamentId}' was not found.");
        }

        var teams = await teamRepository.GetByTournamentIdAsync(request.TournamentId, cancellationToken);

        return teams.Select(t => t.ToResponse()).ToList();
    }
}
