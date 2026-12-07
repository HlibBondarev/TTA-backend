using Dapper;
using System.Data;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Base;

namespace TTA.DataAccess.Repository;

/// <summary>
/// Repository for managing Team entities in PostgreSQL using Dapper.
/// Inherits from <see cref="EntityRepositoryBase{Guid, Team}"/> for common CRUD logic.
/// </summary>
/// <param name="connectionFactory">The factory to create database connections.</param>
public class TeamRepository(IDbConnectionFactory connectionFactory)
    : EntityRepositoryBase<Guid, Team>(connectionFactory), ITeamRepository
{
    /// <inheritdoc />
    public async Task<Team> CreateTeamAsync(Team team, CancellationToken cancellationToken = default)
    {
        // No manual parameter mapping needed. 
        // Dapper maps all properties of the 'team' object (including Enum as int)
        // to the @parameters in SqlStatements.ForTeams.UpsertTeam.
        return await CreateOrUpdate(
            team,
            SqlStatements.ForTeams.UpsertTeam,
            new DynamicParameters(team),
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<IEnumerable<Team>> GetByClubIdAsync(Guid clubId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.ClubId, clubId);

        // Aligned with TeamRepository: use GetByPropValues for collections
        return await GetByPropValues(
            SqlStatements.ForTeams.GetTeamsByClub,
            parameters,
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<Team?> GetByIdAsync(Guid id, CancellationToken cancellationToken = default)
    {
        return await GetById(id, SqlStatements.ForTeams.GetTeamById, cancellationToken);
    }

    /// <inheritdoc />
    public async Task<IEnumerable<Team>> GetAllAsync(Guid? sportId = null, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.SportId, sportId, DbType.Guid);

        return await GetByPropValues(
            SqlStatements.ForTeams.GetTeams,
            parameters,
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<IEnumerable<Team>> GetByTournamentIdAsync(Guid tournamentId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.TournamentId, tournamentId);

        return await GetByPropValues(
            SqlStatements.ForTeams.GetTournamentTeams,
            parameters,
            cancellationToken);
    }
}