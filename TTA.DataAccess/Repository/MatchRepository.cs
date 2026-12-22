using Dapper;
using System.Text.Json;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;
using TTA.DataAccess.Repository.Base;
using TTA.DataAccess.Repository.Projections;

namespace TTA.DataAccess.Repository;

/// <summary>
/// Implements match management operations using PostgreSQL storage functions and Base Repository.
/// </summary>
public class MatchRepository(IDbConnectionFactory connectionFactory)
    : EntityRepositoryBase<Guid, Match>(connectionFactory), IMatchRepository
{
    private const string ParamMatchId = "p_match_id";
    private const string ParamTeamId = "p_team_id";
    private const string ParamUserId = "p_user_id";

    /// <inheritdoc />
    public async Task<Match> UpsertMatchAsync(Match match, CancellationToken cancellationToken = default)
    {
        return await CreateOrUpdate(match, SqlStatements.ForMatches.UpsertMatch, null, cancellationToken);
    }

    /// <inheritdoc />
    public async Task<Match?> GetByIdAsync(Guid matchId, CancellationToken cancellationToken = default)
    {
        return await GetById(
            matchId,
            SqlStatements.ForMatches.GetMatchById,
            cancellationToken);
    }

    /// <inheritdoc />
    public async Task<IEnumerable<dynamic>> GetByTournamentIdAsync(Guid tournamentId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add("p_tournament_id", tournamentId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryAsync<dynamic>(new CommandDefinition(
            SqlStatements.ForMatches.GetTournamentMatches,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<dynamic?> GetMatchByIdWithDetailsAsync(Guid matchId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add("p_id", matchId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryFirstOrDefaultAsync<dynamic>(new CommandDefinition(
            SqlStatements.ForMatches.GetMatchWithDetailsById,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<MatchAnalysisSnapshotProjection?> GetMatchAnalysisSnapshotAsync(
        Guid matchId,
        Guid teamId,
        CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.TeamId, teamId);

        using var connection = await OpenConnectionAsync(cancellationToken);

        var context = await connection.QueryFirstOrDefaultAsync<MatchAnalysisContextProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetMatchAnalysisContext,
            parameters,
            cancellationToken: cancellationToken));

        if (context is null)
        {
            return null;
        }

        var lineup = await connection.QueryAsync<MatchAnalysisLineupProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetMatchAnalysisLineup,
            parameters,
            cancellationToken: cancellationToken));

        var sportParameters = new DynamicParameters();
        sportParameters.Add(SqlParameters.SportId, context.SportId);

        var eventDefinitions = await connection.QueryAsync<MatchAnalysisEventDefinitionProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetSystemEventDefinitionsBySport,
            sportParameters,
            cancellationToken: cancellationToken));

        return new MatchAnalysisSnapshotProjection(context, lineup.AsList(), eventDefinitions.AsList());
    }

    /// <inheritdoc />
    public async Task<Match?> CreateQuickMatchAsync(
        Guid matchId,
        Guid sportId,
        string userId,
        Guid configurationId,
        bool isGuestTeam,
        CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.SportId, sportId);
        parameters.Add(SqlParameters.UserId, userId);
        parameters.Add(SqlParameters.ConfigurationId, configurationId);
        parameters.Add(SqlParameters.IsGuestTeam, isGuestTeam);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryFirstOrDefaultAsync<Match>(new CommandDefinition(
            SqlStatements.ForMatches.CreateQuickMatch,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<bool> DeleteAsync(Guid matchId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add("p_id", matchId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.ExecuteScalarAsync<bool>(new CommandDefinition(
            SqlStatements.ForMatches.DeleteMatch,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<IEnumerable<TeamMatchSummaryReportProjection>> GetTeamSummaryReportAsync(Guid matchId, Guid teamId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamMatchId, matchId);
        parameters.Add(ParamTeamId, teamId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryAsync<TeamMatchSummaryReportProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetTeamSummaryReport,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<IEnumerable<PlayerDetailedReportProjection>> GetPlayerDetailedReportAsync(Guid matchId, Guid matchLineupId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamMatchId, matchId);
        parameters.Add("p_match_lineup_id", matchLineupId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryAsync<PlayerDetailedReportProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetPlayerDetailedReport,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<bool> CatchMatchAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamUserId, userId);
        parameters.Add(ParamMatchId, matchId);
        parameters.Add(ParamTeamId, teamId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.ExecuteScalarAsync<bool>(new CommandDefinition(
            SqlStatements.ForMatches.CatchUserMatch,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<bool> UncatchMatchAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamUserId, userId);
        parameters.Add(ParamMatchId, matchId);
        parameters.Add(ParamTeamId, teamId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.ExecuteScalarAsync<bool>(new CommandDefinition(
            SqlStatements.ForMatches.UncatchUserMatch,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<bool> IsMatchCatchedByUserAsync(Guid matchId, Guid teamId, string userId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamUserId, userId);
        parameters.Add(ParamMatchId, matchId);
        parameters.Add(ParamTeamId, teamId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.ExecuteScalarAsync<bool>(new CommandDefinition(
            SqlStatements.ForMatches.IsMatchCatchedByUser,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<IEnumerable<MatchWithDetailsProjection>> GetCatchedMatchesByUserIdAsync(string userId, CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(ParamUserId, userId);

        using var connection = await OpenConnectionAsync(cancellationToken);
        return await connection.QueryAsync<MatchWithDetailsProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetUserCatchedMatches,
            parameters,
            cancellationToken: cancellationToken));
    }

    /// <inheritdoc />
    public async Task<MatchSyncBatchProjection> SyncMatchBatchAsync(
        Guid matchId,
        IEnumerable<GameEvent> events,
        IEnumerable<TimeAnchor> anchors,
        IEnumerable<PlayerPresence> presences,
        CancellationToken cancellationToken = default)
    {
        var eventsList = events.ToList();
        var anchorsList = anchors.ToList();
        var presencesList = presences.ToList();

        var eventsJson = JsonSerializer.Serialize(eventsList.Select(e => new
        {
            id = e.Id,
            matchlineupid = e.MatchLineupId,
            eventdefinitionid = e.EventDefinitionId,
            periodnumber = e.PeriodNumber,
            eventtimestamp = e.EventTimestamp,
            normalizedmatchtime = e.NormalizedMatchTime,
            isleadtogoal = e.IsLeadToGoal,
            locationx = e.LocationX,
            locationy = e.LocationY,
            shotlocationx = e.ShotLocationX,
            shotlocationy = e.ShotLocationY,
            createdat = e.CreatedAt,
            isnormalizedtimelocked = e.IsNormalizedTimeLocked,
            videotimesec = e.VideoTimeSec
        }));

        var anchorsJson = JsonSerializer.Serialize(anchorsList.Select(a => new
        {
            id = a.Id,
            matchid = a.MatchId,
            teamid = a.TeamId,
            periodnumber = a.PeriodNumber,
            type = (int)a.Type,
            timestamp = a.Timestamp,
            videotimesec = a.VideoTimeSec
        }));

        var presencesJson = JsonSerializer.Serialize(presencesList.Select(p => new
        {
            id = p.Id,
            matchlineupid = p.MatchLineupId,
            periodnumber = p.PeriodNumber,
            timein = p.TimeIn,
            timeout = p.TimeOut,
            timeinvideosec = p.TimeInVideoSec,
            timeoutvideosec = p.TimeOutVideoSec
        }));

        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.Events, eventsJson);
        parameters.Add(SqlParameters.Anchors, anchorsJson);
        parameters.Add(SqlParameters.Presences, presencesJson);

        using var connection = await OpenConnectionAsync(cancellationToken);

        var result = await connection.QueryFirstOrDefaultAsync<MatchSyncBatchProjection>(new CommandDefinition(
            SqlStatements.ForMatches.SyncMatchBatch,
            parameters,
            cancellationToken: cancellationToken));

        return result ?? new MatchSyncBatchProjection([], [], []);
    }
}