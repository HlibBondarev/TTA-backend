using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Base;

namespace TTA.DataAccess.Repository.Api;

/// <summary>
/// Defines specialized data access operations for the <see cref="Tournament"/> entity.
/// </summary>
public interface ITournamentRepository : IEntityRepositoryBase<Guid, Tournament>
{
    /// <summary>
    /// Creates a new tournament or updates an existing one using a specialized database storage function.
    /// </summary>
    /// <param name="entity">The tournament entity to persist.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task that represents the asynchronous operation, containing the persisted tournament record.</returns>
    Task<Tournament> CreateOrUpdate(Tournament entity, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves a tournament by its unique identifier using a database storage function.
    /// </summary>
    /// <param name="id">The unique identifier of the tournament.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task that represents the asynchronous operation, containing the tournament if found; otherwise, null.</returns>
    Task<Tournament?> GetByIdAsync(Guid id, CancellationToken cancellationToken = default);

    /// <summary>
    /// Retrieves tournaments ordered by start date (newest first) and then by name using a database storage function.
    /// </summary>
    /// <param name="sportId">An optional sport identifier to filter by; <c>null</c> returns tournaments of every sport.</param>
    /// <param name="includeJit">Whether JIT Quick Match tournaments are included; <c>false</c> by default.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task that represents the asynchronous operation, containing the matching tournaments.</returns>
    Task<IEnumerable<Tournament>> GetAllAsync(Guid? sportId = null, bool includeJit = false, CancellationToken cancellationToken = default);
}