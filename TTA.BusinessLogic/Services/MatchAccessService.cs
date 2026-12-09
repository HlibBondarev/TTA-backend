using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Enums;
using TTA.Common.Exceptions;
using TTA.Common.Extensions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Services;

/// <inheritdoc cref="IMatchAccessService" />
/// <param name="accessService">The service evaluating stored access policies (used for the Global Admin check).</param>
/// <param name="matchRepository">The repository used to load matches.</param>
/// <param name="tournamentRepository">The repository used to load tournaments.</param>
/// <param name="logger">The logger instance for authorization diagnostics.</param>
public class MatchAccessService(
    IAccessService accessService,
    IMatchRepository matchRepository,
    ITournamentRepository tournamentRepository,
    ILogger<MatchAccessService> logger) : IMatchAccessService
{
    private const string TournamentForbiddenMessage = "You do not have permission to manage this tournament.";
    private const string MatchForbiddenMessage = "You do not have permission to modify this match.";

    private readonly IAccessService _accessService = accessService;
    private readonly IMatchRepository _matchRepository = matchRepository;
    private readonly ITournamentRepository _tournamentRepository = tournamentRepository;
    private readonly ILogger<MatchAccessService> _logger = logger;

    /// <inheritdoc />
    public async Task<bool> IsGlobalAdminAsync(string userId, CancellationToken cancellationToken = default)
    {
        if (string.IsNullOrWhiteSpace(userId))
        {
            return false;
        }

        return await _accessService.HasAccessAsync(
            userId,
            AppRole.FullControl,
            TargetScope.Global,
            null,
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<bool> CanManageTournamentAsync(string userId, Tournament tournament, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(tournament);

        return IsSameUser(tournament.OwnerId, userId)
               || await IsGlobalAdminAsync(userId, cancellationToken);
    }

    /// <inheritdoc />
    public async Task<bool> CanManageMatchAsync(string userId, Match match, Tournament tournament, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(match);
        ArgumentNullException.ThrowIfNull(tournament);

        if (match.TournamentId != tournament.Id)
        {
            // Fail closed: ownership of an unrelated tournament never grants access to the match
            return false;
        }

        // JIT Quick Matches share one sandbox tournament, so they are scoped to their creator instead of the tournament owner
        var managerId = tournament.IsJit ? match.CreatedByUserId : tournament.OwnerId;

        return IsSameUser(managerId, userId)
               || await IsGlobalAdminAsync(userId, cancellationToken);
    }

    /// <inheritdoc />
    public async Task<Tournament> EnsureCanManageTournamentAsync(string userId, Guid tournamentId, CancellationToken cancellationToken = default)
    {
        var tournament = await _tournamentRepository.GetByIdAsync(tournamentId, cancellationToken)
            ?? throw new NotFoundException($"Tournament with ID {tournamentId} was not found.");

        if (!await CanManageTournamentAsync(userId, tournament, cancellationToken))
        {
            _logger.LogWarning("User {UserId} is not authorized to manage tournament {TournamentId}.",
                userId.MaskAuthId(), tournamentId);
            throw new ForbiddenException(TournamentForbiddenMessage);
        }

        return tournament;
    }

    /// <inheritdoc />
    public async Task<Match> EnsureCanManageMatchAsync(string userId, Guid matchId, CancellationToken cancellationToken = default)
    {
        var match = await _matchRepository.GetByIdAsync(matchId, cancellationToken)
            ?? throw new NotFoundException($"Match with ID {matchId} was not found.");

        var tournament = await _tournamentRepository.GetByIdAsync(match.TournamentId, cancellationToken)
            ?? throw new NotFoundException("Associated tournament not found.");

        if (!await CanManageMatchAsync(userId, match, tournament, cancellationToken))
        {
            _logger.LogWarning("User {UserId} is not authorized to modify match {MatchId} (JIT tournament: {IsJit}).",
                userId.MaskAuthId(), matchId, tournament.IsJit);
            throw new ForbiddenException(MatchForbiddenMessage);
        }

        return match;
    }

    /// <summary>
    /// Compares a stored manager identifier with the current user identifier using ordinal semantics.
    /// A missing identifier on either side never matches (fail closed).
    /// </summary>
    /// <param name="managerId">The stored identifier of the user allowed to manage the resource.</param>
    /// <param name="userId">The identifier of the current user.</param>
    /// <returns><c>true</c> if both identifiers are present and equal; otherwise, <c>false</c>.</returns>
    private static bool IsSameUser(string? managerId, string? userId)
        => !string.IsNullOrWhiteSpace(managerId)
           && !string.IsNullOrWhiteSpace(userId)
           && string.Equals(managerId, userId, StringComparison.Ordinal);
}
