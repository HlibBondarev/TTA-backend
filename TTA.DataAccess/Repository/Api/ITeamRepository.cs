using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Base;

namespace TTA.DataAccess.Repository.Api;

/// <summary>
/// Defines data access operations for the Team entity.
/// Inherits from <see cref="IEntityRepositoryBase{Guid, Team}"/> for common operations.
/// </summary>
public interface ITeamRepository : IEntityRepositoryBase<Guid, Team>
{
    /// <summary>
    /// Persists a new team or updates an existing one in the database.
    /// </summary>
    /// <param name="team">The team entity to persist.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The persisted <see cref="Team"/> entity.</returns>
    Task<Team> CreateTeamAsync(Team team, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves all teams associated with a specific club.
    /// </summary>
    /// <param name="clubId">The unique identifier of the club.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>A collection of <see cref="Team"/> entities belonging to the club.</returns>
    Task<IEnumerable<Team>> GetByClubIdAsync(Guid clubId, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves the team associated with a specific id.
    /// </summary>
    /// <param name="id">The unique identifier of the team.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>The <see cref="Team"/> with a specific id if found; otherwise, null.</returns>
    Task<Team?> GetByIdAsync(Guid id, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves all teams ordered by name, optionally filtered by sport.
    /// </summary>
    /// <param name="sportId">An optional sport identifier to filter by; <c>null</c> returns teams of every sport.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>A collection of matching <see cref="Team"/> entities.</returns>
    Task<IEnumerable<Team>> GetAllAsync(Guid? sportId = null, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves the distinct teams registered in the player rosters of a tournament, ordered by name.
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <param name="cancellationToken">The cancellation token.</param>
    /// <returns>A collection of <see cref="Team"/> entities registered in the tournament.</returns>
    Task<IEnumerable<Team>> GetByTournamentIdAsync(Guid tournamentId, CancellationToken cancellationToken = default);
}
