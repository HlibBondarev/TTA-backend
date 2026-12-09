using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Clubs.DTOs;
using TTA.BusinessLogic.Features.Clubs.Queries;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Clubs.Handlers;

/// <summary>
/// Handles <see cref="GetClubsQuery"/> requests.
/// </summary>
/// <param name="repository">The club repository.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetClubsHandler(
    IClubRepository repository,
    ILogger<GetClubsHandler> logger)
    : IRequestHandler<GetClubsQuery, IEnumerable<ClubResponse>>
{
    /// <summary>
    /// Retrieves the club catalog.
    /// </summary>
    /// <param name="request">The query request.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>All clubs ordered by name; an empty collection when none exist.</returns>
    public async Task<IEnumerable<ClubResponse>> Handle(GetClubsQuery request, CancellationToken cancellationToken)
    {
        logger.LogInformation("Retrieving all clubs.");

        var clubs = await repository.GetAllAsync(cancellationToken);

        return clubs.Select(c => c.ToResponse()).ToList();
    }
}
