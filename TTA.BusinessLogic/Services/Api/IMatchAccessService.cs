using TTA.Common.Exceptions;
using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Services.Api;

/// <summary>
/// Centralizes write (management) authorization for tournaments and their matches.
/// </summary>
/// <remarks>
/// Authorization matrix:
/// <list type="bullet">
/// <item><description>Global Admin (active <c>FullControl</c> policy for the <c>Global</c> scope) may manage everything.</description></item>
/// <item><description>Tournaments (official and JIT): only the tournament owner.</description></item>
/// <item><description>Matches of an official tournament: only the tournament owner.</description></item>
/// <item><description>Matches of a JIT (Quick Match) tournament: only the match creator; a match without a creator is admin-only (fail closed).</description></item>
/// </list>
/// Team-scoped policies (for example the <c>TeamEditor</c> role) do not grant any of these permissions.
/// </remarks>
public interface IMatchAccessService
{
    /// <summary>
    /// Determines whether the user is a Global Admin, i.e. holds an active <c>FullControl</c> policy for the <c>Global</c> scope.
    /// </summary>
    /// <param name="userId">The unique identifier of the user (Auth0 sub).</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns><c>true</c> if the user is a Global Admin; otherwise, <c>false</c>.</returns>
    Task<bool> IsGlobalAdminAsync(string userId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Determines whether the user may manage the tournament (update it, schedule matches, manage rosters).
    /// </summary>
    /// <param name="userId">The unique identifier of the user (Auth0 sub).</param>
    /// <param name="tournament">The tournament to check.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns><c>true</c> if the user is the tournament owner or a Global Admin; otherwise, <c>false</c>.</returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="tournament"/> is <c>null</c>.</exception>
    Task<bool> CanManageTournamentAsync(string userId, Tournament tournament, CancellationToken cancellationToken = default);

    /// <summary>
    /// Determines whether the user may modify the match and its tracking data (lineups, events, anchors, presences, results).
    /// </summary>
    /// <param name="userId">The unique identifier of the user (Auth0 sub).</param>
    /// <param name="match">The match to check.</param>
    /// <param name="tournament">The tournament the match belongs to.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>
    /// <c>true</c> if the user is a Global Admin, the creator of a JIT Quick Match, or the owner of the official
    /// tournament of the match; otherwise (including a tournament that does not own the match), <c>false</c>.
    /// </returns>
    /// <exception cref="ArgumentNullException">Thrown when <paramref name="match"/> or <paramref name="tournament"/> is <c>null</c>.</exception>
    Task<bool> CanManageMatchAsync(string userId, Match match, Tournament tournament, CancellationToken cancellationToken = default);

    /// <summary>
    /// Loads the tournament and ensures the user may manage it.
    /// </summary>
    /// <param name="userId">The unique identifier of the user (Auth0 sub).</param>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The authorized tournament.</returns>
    /// <exception cref="NotFoundException">Thrown when the tournament does not exist.</exception>
    /// <exception cref="ForbiddenException">Thrown when the user may not manage the tournament.</exception>
    Task<Tournament> EnsureCanManageTournamentAsync(string userId, Guid tournamentId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Loads the match and its tournament and ensures the user may modify the match.
    /// </summary>
    /// <param name="userId">The unique identifier of the user (Auth0 sub).</param>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The authorized match.</returns>
    /// <exception cref="NotFoundException">Thrown when the match or its tournament does not exist.</exception>
    /// <exception cref="ForbiddenException">Thrown when the user may not modify the match.</exception>
    Task<Match> EnsureCanManageMatchAsync(string userId, Guid matchId, CancellationToken cancellationToken = default);
}
