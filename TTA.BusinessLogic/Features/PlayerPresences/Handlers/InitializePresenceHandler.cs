using MediatR;
using Microsoft.Extensions.Logging;
using Npgsql;
using TTA.BusinessLogic.Features.PlayerPresences.Commands;
using TTA.Common.Exceptions;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.PlayerPresences.Handlers;

/// <summary>
/// Handles the manual/explicit initialization of player presence records at the start of any period.
/// Every lineup entry in the request must belong to the target match.
/// </summary>
/// <param name="playerPresenceRepository">The data access repository interface for player presence tracking tasks.</param>
/// <param name="matchRepository">The database query access gateway for evaluating match validity states.</param>
/// <param name="matchLineupRepository">The repository used to verify that lineup entries belong to the target match.</param>
/// <param name="logger">The infrastructure logging framework object instance used for troubleshooting steps tracking.</param>
public class InitializePresenceHandler(
    IPlayerPresenceRepository playerPresenceRepository,
    IMatchRepository matchRepository,
    IMatchLineupRepository matchLineupRepository,
    ILogger<InitializePresenceHandler> logger) : IRequestHandler<InitializePresenceCommand>
{
    private readonly IPlayerPresenceRepository _playerPresenceRepository = playerPresenceRepository;
    private readonly IMatchRepository _matchRepository = matchRepository;
    private readonly IMatchLineupRepository _matchLineupRepository = matchLineupRepository;
    private readonly ILogger<InitializePresenceHandler> _logger = logger;

    /// <summary>
    /// Handles processing for the bulk initial lineup session generation sequence.
    /// </summary>
    /// <param name="request">The specialized incoming command descriptor holding required data payload values.</param>
    /// <param name="cancellationToken">A security token propagation element targeting task cancel flags tracking.</param>
    /// <returns>A task runtime completion confirmation promise wrapper object.</returns>
    /// <exception cref="NotFoundException">
    /// Thrown if the targeted parent match does not exist, or one or more lineup entries do not belong to it.
    /// </exception>
    /// <exception cref="ConflictException">Thrown when underlying entity mapping structures or storage definitions throw constraint exceptions.</exception>
    public async Task Handle(InitializePresenceCommand request, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Initializing presence for {Count} players in Match {MatchId}, Period {Period}.",
            request.PresenceItems.Count(), request.MatchId, request.PeriodNumber);

        var match = await _matchRepository.GetByIdAsync(request.MatchId, cancellationToken);
        if (match == null)
        {
            throw new NotFoundException($"Match with ID {request.MatchId} was not found.");
        }

        await EnsureLineupsBelongToMatchAsync(request, cancellationToken);

        try
        {
            await _playerPresenceRepository.InitializePeriodPresenceAsync(
                request.MatchId,
                request.PeriodNumber,
                request.TimeIn,
                request.PresenceItems.Select(x => (x.Id, x.MatchLineupId)),
                request.TimeInVideoSec,
                cancellationToken);
        }
        catch (PostgresException ex) when (ex.SqlState == "23503")
        {
            throw new ConflictException("One or more provided player lineup IDs do not exist in the match protocol.", ex);
        }
        catch (PostgresException ex) when (ex.SqlState == "P0001") // Custom PL/pgSQL exception (cross-match lineup guard)
        {
            _logger.LogWarning(ex, "Presence initialization failed due to database business rule: {Message}", ex.MessageText);
            throw new ConflictException(ex.MessageText, ex);
        }
    }

    /// <summary>
    /// Ensures that every lineup entry referenced by the request belongs to the target match
    /// (prevents injecting presences for lineups of another match).
    /// </summary>
    /// <param name="request">The presence initialization command.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <exception cref="NotFoundException">Thrown when one or more lineup entries do not belong to the match.</exception>
    private async Task EnsureLineupsBelongToMatchAsync(InitializePresenceCommand request, CancellationToken cancellationToken)
    {
        var matchLineups = await _matchLineupRepository.GetMatchLineupsAsync(request.MatchId, cancellationToken);
        var validLineupIds = matchLineups.Select(l => l.Id).ToHashSet();

        var invalidLineupIds = request.PresenceItems
            .Select(item => item.MatchLineupId)
            .Where(id => !validLineupIds.Contains(id))
            .Distinct()
            .ToList();

        if (invalidLineupIds.Count == 0)
        {
            return;
        }

        _logger.LogWarning("Presence initialization request for Match {MatchId} contains invalid or cross-match lineup IDs: {InvalidIds}",
            request.MatchId, string.Join(',', invalidLineupIds));
        throw new NotFoundException($"One or more specified player lineup IDs do not belong to Match {request.MatchId}.");
    }
}