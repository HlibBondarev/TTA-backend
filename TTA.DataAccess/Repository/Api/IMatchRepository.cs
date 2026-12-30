using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Base;
using TTA.DataAccess.Repository.Projections;

namespace TTA.DataAccess.Repository.Api;

/// <summary>
/// Defines data access operations for the Match entity.
/// </summary>
public interface IMatchRepository : IEntityRepositoryBase<Guid, Match>
{
    /// <summary>
    /// Persists a match entity to the database using an upsert operation.
    /// </summary>
    /// <param name="match">The match entity to save.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The persisted match entity.</returns>
    Task<Match> UpsertMatchAsync(Match match, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves a match by its unique identifier.
    /// </summary>
    /// <param name="matchId">The match unique identifier.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The match entity if found.</returns>
    Task<Match?> GetByIdAsync(Guid matchId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves all matches belonging to a specific tournament.
    /// Returns dynamic objects to include joined metadata like team names.
    /// </summary>
    Task<IEnumerable<dynamic>> GetByTournamentIdAsync(Guid tournamentId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves a single match with extended details (like team and tournament names) using a dynamic result.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match to retrieve.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A dynamic object containing all match details if found; otherwise, null.</returns>
    Task<dynamic?> GetMatchByIdWithDetailsAsync(Guid matchId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves everything required to build a match analysis snapshot for a match and a tracked team:
    /// match context, participating teams, sport, the actual sport configuration, the tracked team lineup,
    /// the active system-level event definitions of the sport and their allowed pairs.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the tracked team.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>
    /// The snapshot projection (with an empty lineup when the team has no lineup entries);
    /// or <c>null</c> when the match does not exist or the team does not participate in it.
    /// </returns>
    Task<MatchAnalysisSnapshotProjection?> GetMatchAnalysisSnapshotAsync(
        Guid matchId,
        Guid teamId,
        CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves everything required to build a match studio snapshot: match context, sport, the actual sport configuration,
    /// the lineups of both teams, the active system-level event definitions of the sport and their allowed pairs.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>
    /// The snapshot projection (with an empty lineup for every team without lineup entries); or <c>null</c> when the match does not exist.
    /// </returns>
    Task<MatchStudioSnapshotProjection?> GetMatchStudioSnapshotAsync(
        Guid matchId,
        CancellationToken cancellationToken = default);

    /// <summary>
    /// Creates a quick match record using the client-generated match ID on top of the seeded quick match sandbox
    /// (teams, JIT tournament and rosters for the sport configuration), and automatically tracks the selected team
    /// for the user based on <paramref name="isGuestTeam"/>. No teams, tournaments or rosters are created.
    /// </summary>
    /// <param name="matchId">The client-generated unique identifier for the match.</param>
    /// <param name="sportId">The unique identifier of the sport.</param>
    /// <param name="userId">The requesting user identifier used for tracking and JIT garbage collection.</param>
    /// <param name="configurationId">The mandatory unique identifier of the sport configuration.</param>
    /// <param name="isGuestTeam">Flag indicating whether to track the guest team (<c>true</c>) or home team (<c>false</c>).</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The created <see cref="Match"/> entity if successful; otherwise, null.</returns>
    Task<Match?> CreateQuickMatchAsync(
        Guid matchId,
        Guid sportId,
        string userId,
        Guid configurationId,
        bool isGuestTeam,
        CancellationToken cancellationToken = default);

    /// <summary>
    /// Deletes a match record by its unique identifier.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match to delete.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task returning true if the record was successfully deleted; otherwise, false.</returns>
    Task<bool> DeleteAsync(Guid matchId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves the team summary report projection for a specific team in a match.
    /// The play percentage is computed from stoppage-excluded, normalized clean time over the team's played periods.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team whose players and time anchors are used.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The summary report rows of the team's lineup entries, ordered by jersey number.</returns>
    Task<IEnumerable<TeamMatchSummaryReportProjection>> GetTeamSummaryReportAsync(Guid matchId, Guid teamId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves the detailed report projection for a specific player match lineup.
    /// </summary>
    Task<IEnumerable<PlayerDetailedReportProjection>> GetPlayerDetailedReportAsync(Guid matchId, Guid matchLineupId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Links a user to a specific match and team context for tracking.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="userId">The unique identifier of the user.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task returning true if the link was newly created; false if it already existed.</returns>
    Task<bool> CatchMatchAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Removes a tracking link between a user and a specific match/team context.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="userId">The unique identifier of the user.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task returning true if the record was successfully deleted; otherwise, false.</returns>
    Task<bool> UncatchMatchAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Checks whether a user tracks a specific match and team context.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="userId">The unique identifier of the user.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task returning true if the record exists; otherwise, false.</returns>
    Task<bool> IsMatchCatchedByUserAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves all detailed matches tracked by a specific user.
    /// </summary>
    /// <param name="userId">The unique identifier of the user.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A collection of detailed match projections tracked by the user.</returns>
    Task<IEnumerable<MatchWithDetailsProjection>> GetCatchedMatchesByUserIdAsync(string userId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Persists a batch of game events, time anchors, and player presences for a match in a single atomic transaction.
    /// </summary>
    /// <param name="matchId">The unique database reference key for the target match.</param>
    /// <param name="events">Collection of game event entities to sync.</param>
    /// <param name="anchors">Collection of time anchor entities to sync.</param>
    /// <param name="presences">Collection of player presence entities to sync.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A projection containing arrays of successfully synchronized entity identifiers.</returns>
    Task<MatchSyncBatchProjection> SyncMatchBatchAsync(
        Guid matchId,
        IEnumerable<GameEvent> events,
        IEnumerable<TimeAnchor> anchors,
        IEnumerable<PlayerPresence> presences,
        CancellationToken cancellationToken = default);

    /// <summary>
    /// Atomically replaces the timeline of the published teams of a match, updates the match metadata and, when requested,
    /// recalculates the clean time of those teams. Nothing is changed when any step fails.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="data">The published teams, their timeline and the optional match metadata.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifiers of the published entities and normalized teams, and the match metadata stored after the publish.</returns>
    /// <exception cref="Npgsql.PostgresException">
    /// Thrown with SQLSTATE <c>P0002</c> when the match does not exist, <c>P0001</c> when a business rule is violated, and
    /// <c>23503</c> or <c>23514</c> when the payload violates a database constraint.
    /// </exception>
    Task<MatchStudioPublishProjection> PublishMatchStudioDataAsync(
        Guid matchId,
        MatchStudioPublishData data,
        CancellationToken cancellationToken = default);
}