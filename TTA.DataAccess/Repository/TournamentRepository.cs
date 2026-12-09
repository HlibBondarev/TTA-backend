using Dapper;
using System.Data;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Base;

namespace TTA.DataAccess.Repository;

/// <summary>
/// Provides PostgreSQL implementation for tournament data access using Dapper and storage functions.
/// </summary>
/// <param name="connectionFactory">The factory to create database connections.</param>
public class TournamentRepository(IDbConnectionFactory connectionFactory)
    : EntityRepositoryBase<Guid, Tournament>(connectionFactory), ITournamentRepository
{
    /// <inheritdoc />
    public async Task<Tournament> CreateOrUpdate(Tournament entity, CancellationToken cancellationToken = default)
    {
        // Reusing the base CreateOrUpdate logic by passing the specific SQL statement for tournaments.
        return await base.CreateOrUpdate(
            entity,
            SqlStatements.ForTournaments.UpsertTournament,
            null,
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<Tournament?> GetByIdAsync(Guid id, CancellationToken cancellationToken = default)
    {
        using var connection = GetConnection();

        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.Id, id);

        return await connection.QueryFirstOrDefaultAsync<Tournament>(
            new CommandDefinition(
                SqlStatements.ForTournaments.GetTournamentById,
                parameters,
                cancellationToken: cancellationToken)
        );
    }

    /// <inheritdoc />
    public async Task<IEnumerable<Tournament>> GetAllAsync(Guid? sportId = null, bool includeJit = false, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.SportId, sportId, DbType.Guid);
        parameters.Add(SqlParameters.IncludeJit, includeJit, DbType.Boolean);

        return await GetByPropValues(
            SqlStatements.ForTournaments.GetTournaments,
            parameters,
            cancellationToken);
    }
}