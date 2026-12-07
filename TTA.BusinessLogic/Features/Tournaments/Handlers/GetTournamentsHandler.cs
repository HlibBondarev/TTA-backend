using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Tournaments.Handlers;

/// <summary>
/// Handles <see cref="GetTournamentsQuery"/> requests.
/// </summary>
/// <param name="repository">The tournament repository.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetTournamentsHandler(
    ITournamentRepository repository,
    ILogger<GetTournamentsHandler> logger)
    : IRequestHandler<GetTournamentsQuery, IEnumerable<TournamentResponse>>
{
    /// <summary>
    /// Retrieves the tournament catalog.
    /// </summary>
    /// <param name="request">The query containing the optional sport filter and the JIT flag.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The matching tournaments; an empty collection when none match.</returns>
    public async Task<IEnumerable<TournamentResponse>> Handle(GetTournamentsQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation(
            "Retrieving tournaments (SportId: {SportId}, IncludeJit: {IncludeJit}).",
            request.SportId, request.IncludeJit);

        var tournaments = await repository.GetAllAsync(request.SportId, request.IncludeJit, cancellationToken);

        return tournaments.Select(t => t.ToResponse()).ToList();
    }
}
