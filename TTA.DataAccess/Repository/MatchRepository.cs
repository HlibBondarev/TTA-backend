using Dapper;
using System.Data;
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

        var lineup = await QueryLineupAsync(connection, matchId, teamId, cancellationToken);
        var eventDefinitions = await QuerySystemEventDefinitionsAsync(connection, context.SportId, cancellationToken);
        var eventDefinitionPairs = await QueryEventDefinitionPairsAsync(connection, context.SportId, cancellationToken);

        return new MatchAnalysisSnapshotProjection(context, lineup, eventDefinitions, eventDefinitionPairs);
    }

    /// <inheritdoc />
    public async Task<MatchStudioSnapshotProjection?> GetMatchStudioSnapshotAsync(
        Guid matchId,
        CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);

        using var connection = await OpenConnectionAsync(cancellationToken);

        var context = await connection.QueryFirstOrDefaultAsync<MatchAnalysisContextProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetMatchStudioContext,
            parameters,
            cancellationToken: cancellationToken));

        if (context is null)
        {
            return null;
        }

        var homeLineup = await QueryLineupAsync(connection, matchId, context.HomeTeamId, cancellationToken);
        var guestLineup = await QueryLineupAsync(connection, matchId, context.GuestTeamId, cancellationToken);
        var eventDefinitions = await QuerySystemEventDefinitionsAsync(connection, context.SportId, cancellationToken);
        var eventDefinitionPairs = await QueryEventDefinitionPairsAsync(connection, context.SportId, cancellationToken);

        return new MatchStudioSnapshotProjection(context, homeLineup, guestLineup, eventDefinitions, eventDefinitionPairs);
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
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.Events, SerializeEvents(events));
        parameters.Add(SqlParameters.Anchors, SerializeAnchors(anchors));
        parameters.Add(SqlParameters.Presences, SerializePresences(presences));

        using var connection = await OpenConnectionAsync(cancellationToken);

        var result = await connection.QueryFirstOrDefaultAsync<MatchSyncBatchProjection>(new CommandDefinition(
            SqlStatements.ForMatches.SyncMatchBatch,
            parameters,
            cancellationToken: cancellationToken));

        return result ?? new MatchSyncBatchProjection([], [], []);
    }

    /// <inheritdoc />
    public async Task<MatchStudioPublishProjection> PublishMatchStudioDataAsync(
        Guid matchId,
        MatchStudioPublishData data,
        CancellationToken cancellationToken = default)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.TeamIds, data.TeamIds.ToArray());
        parameters.Add(SqlParameters.Events, SerializeEvents(data.Events));
        parameters.Add(SqlParameters.Anchors, SerializeAnchors(data.Anchors));
        parameters.Add(SqlParameters.Presences, SerializePresences(data.Presences));
        parameters.Add(SqlParameters.HomeScore, data.HomeScore, DbType.Int32);
        parameters.Add(SqlParameters.GuestScore, data.GuestScore, DbType.Int32);
        parameters.Add(SqlParameters.Temperature, data.Temperature, DbType.Double);
        parameters.Add(SqlParameters.ReviewVideoUrl, data.ReviewVideoUrl, DbType.String);
        parameters.Add(SqlParameters.NormalizeTime, data.NormalizeTime);

        return await ExecuteQueryInTransaction<MatchStudioPublishProjection>(
            SqlStatements.ForMatches.PublishMatchStudioData,
            parameters,
            cancellationToken);
    }

    /// <summary>
    /// Reads the lineup of one team of a match on an open connection.
    /// </summary>
    private static async Task<IReadOnlyList<MatchAnalysisLineupProjection>> QueryLineupAsync(
        IDbConnection connection,
        Guid matchId,
        Guid teamId,
        CancellationToken cancellationToken)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.MatchId, matchId);
        parameters.Add(SqlParameters.TeamId, teamId);

        var lineup = await connection.QueryAsync<MatchAnalysisLineupProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetMatchAnalysisLineup,
            parameters,
            cancellationToken: cancellationToken));

        return lineup.AsList();
    }

    /// <summary>
    /// Reads the active system-level event definitions of a sport on an open connection.
    /// </summary>
    private static async Task<IReadOnlyList<MatchAnalysisEventDefinitionProjection>> QuerySystemEventDefinitionsAsync(
        IDbConnection connection,
        Guid sportId,
        CancellationToken cancellationToken)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.SportId, sportId);

        var eventDefinitions = await connection.QueryAsync<MatchAnalysisEventDefinitionProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetSystemEventDefinitionsBySport,
            parameters,
            cancellationToken: cancellationToken));

        return eventDefinitions.AsList();
    }

    /// <summary>
    /// Reads the allowed pairs of active system-level event definitions of a sport on an open connection.
    /// </summary>
    private static async Task<IReadOnlyList<MatchAnalysisEventDefinitionPairProjection>> QueryEventDefinitionPairsAsync(
        IDbConnection connection,
        Guid sportId,
        CancellationToken cancellationToken)
    {
        var parameters = new DynamicParameters();
        parameters.Add(SqlParameters.SportId, sportId);

        var pairs = await connection.QueryAsync<MatchAnalysisEventDefinitionPairProjection>(new CommandDefinition(
            SqlStatements.ForMatches.GetEventDefinitionPairsBySport,
            parameters,
            cancellationToken: cancellationToken));

        return pairs.AsList();
    }

    /// <summary>
    /// Serializes game events to the JSON array read by <c>public.sync_match_batch</c>.
    /// </summary>
    private static string SerializeEvents(IEnumerable<GameEvent> events) => JsonSerializer.Serialize(events.Select(e => new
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

    /// <summary>
    /// Serializes time anchors to the JSON array read by <c>public.sync_match_batch</c>.
    /// </summary>
    private static string SerializeAnchors(IEnumerable<TimeAnchor> anchors) => JsonSerializer.Serialize(anchors.Select(a => new
    {
        id = a.Id,
        matchid = a.MatchId,
        teamid = a.TeamId,
        periodnumber = a.PeriodNumber,
        type = (int)a.Type,
        timestamp = a.Timestamp,
        videotimesec = a.VideoTimeSec
    }));

    /// <summary>
    /// Serializes player presences to the JSON array read by <c>public.sync_match_batch</c>.
    /// </summary>
    private static string SerializePresences(IEnumerable<PlayerPresence> presences) => JsonSerializer.Serialize(presences.Select(p => new
    {
        id = p.Id,
        matchlineupid = p.MatchLineupId,
        periodnumber = p.PeriodNumber,
        timein = p.TimeIn,
        timeout = p.TimeOut,
        timeinvideosec = p.TimeInVideoSec,
        timeoutvideosec = p.TimeOutVideoSec
    }));
}