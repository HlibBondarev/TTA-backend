using System.Data;
using System.Reflection;
using System.Text.Json;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.DataAccess.Repository.Projections;
using TTA.DataAccess.Tests.Repository.Fakes;

namespace TTA.DataAccess.Tests.Repository;

/// <summary>
/// Unit tests for the match studio operations of <see cref="MatchRepository"/>: executed statements, parameters,
/// JSON payloads, transaction handling and cancellation token propagation.
/// </summary>
public class MatchStudioRepositoryTests : RecordingRepositoryTestBase
{
    private const string ReviewVideoUrl = "https://video.example/studio.mp4";
    private static readonly DateTime Timestamp = new(2026, 12, 5, 14, 0, 0, DateTimeKind.Utc);

    private readonly MatchRepository _repository;
    private readonly Guid _matchId = Guid.NewGuid();
    private readonly Guid _homeTeamId = Guid.NewGuid();
    private readonly Guid _guestTeamId = Guid.NewGuid();

    public MatchStudioRepositoryTests()
    {
        _repository = new MatchRepository(Factory);
    }

    /// <summary>
    /// Verifies that only the context is queried and <c>null</c> is returned when the match does not exist.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshotAsync_ShouldReturnNull_WhenMatchDoesNotExist()
    {
        // Arrange
        using var cts = new CancellationTokenSource();

        // Act
        var result = await _repository.GetMatchStudioSnapshotAsync(_matchId, cts.Token);

        // Assert
        Assert.Null(result);
        var command = Assert.Single(Connection.Commands);
        Assert.Equal(SqlStatements.ForMatches.GetMatchStudioContext, command.Sql);
        Assert.Equal(_matchId, command.Parameters[SqlParameters.MatchId]);
        Assert.Equal(cts.Token, command.CancellationToken);
    }

    /// <summary>
    /// Verifies that the lineups of both teams are read and assigned to the right side, together with the event definitions
    /// of the match sport and their pairs.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshotAsync_ShouldReadBothLineupsEventDefinitionsAndPairs_WhenMatchExists()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var context = CreateContext();
        var homePlayer = CreatePlayer(1);
        var guestPlayer = CreatePlayer(2);
        var definition = new MatchAnalysisEventDefinitionProjection(Guid.NewGuid(), "Own Goal", "OG", false, true, 1, 0, null, false, PossessionChange.Lost, true);
        var pair = new MatchAnalysisEventDefinitionPairProjection(Guid.NewGuid(), definition.Id, true, false, true);
        Connection.EnqueueResult(ToTable(context));
        Connection.EnqueueResult(ToTable(homePlayer));
        Connection.EnqueueResult(ToTable(guestPlayer));
        Connection.EnqueueResult(ToTable(definition));
        Connection.EnqueueResult(ToTable(pair));

        // Act
        var result = await _repository.GetMatchStudioSnapshotAsync(_matchId, cts.Token);

        // Assert
        Assert.NotNull(result);
        Assert.Equal(context, result.Context);
        Assert.Equal(homePlayer, Assert.Single(result.HomeLineup));
        Assert.Equal(guestPlayer, Assert.Single(result.GuestLineup));
        Assert.Equal(definition, Assert.Single(result.EventDefinitions));
        Assert.Equal(pair, Assert.Single(result.EventDefinitionPairs));

        Assert.Equal(
            [
                SqlStatements.ForMatches.GetMatchStudioContext,
                SqlStatements.ForMatches.GetMatchAnalysisLineup,
                SqlStatements.ForMatches.GetMatchAnalysisLineup,
                SqlStatements.ForMatches.GetSystemEventDefinitionsBySport,
                SqlStatements.ForMatches.GetEventDefinitionPairsBySport
            ],
            Connection.Commands.Select(c => c.Sql));
        Assert.Equal(_homeTeamId, Connection.Commands[1].Parameters[SqlParameters.TeamId]);
        Assert.Equal(_guestTeamId, Connection.Commands[2].Parameters[SqlParameters.TeamId]);
        Assert.Equal(context.SportId, Connection.Commands[3].Parameters[SqlParameters.SportId]);
        Assert.Equal(context.SportId, Connection.Commands[4].Parameters[SqlParameters.SportId]);
        Assert.All(Connection.Commands, c => Assert.Equal(cts.Token, c.CancellationToken));
    }

    /// <summary>
    /// Verifies the parameters and JSON payloads of the publish call, the returned summary and the committed transaction.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldSendPayloadAndCommit()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var data = CreatePublishData();
        var eventId = data.Events.Single().Id;
        Connection.EnqueueResult(CreatePublishResult([eventId], [_homeTeamId, _guestTeamId]));

        // Act
        var result = await _repository.PublishMatchStudioDataAsync(_matchId, data, cts.Token);

        // Assert
        Assert.Equal([eventId], result.SyncedEventIds);
        Assert.Empty(result.SyncedAnchorIds);
        Assert.Empty(result.SyncedPresenceIds);
        Assert.Equal([_homeTeamId, _guestTeamId], result.NormalizedTeamIds);
        Assert.Equal(5, result.HomeScore);
        Assert.Null(result.GuestScore);
        Assert.Equal(ReviewVideoUrl, result.ReviewVideoUrl);

        var command = Assert.Single(Connection.Commands);
        Assert.Contains("public.publish_match_studio_data(", command.Sql);
        Assert.Equal(cts.Token, command.CancellationToken);
        Assert.Equal(_matchId, command.Parameters[SqlParameters.MatchId]);
        Assert.Equal([_homeTeamId, _guestTeamId], GetTeamIds(command));
        Assert.Equal(5, command.Parameters[SqlParameters.HomeScore]);
        Assert.Equal(4, command.Parameters[SqlParameters.GuestScore]);
        Assert.Equal(26.5, command.Parameters[SqlParameters.Temperature]);
        Assert.Equal(ReviewVideoUrl, command.Parameters[SqlParameters.ReviewVideoUrl]);
        Assert.False(Assert.IsType<bool>(command.Parameters[SqlParameters.NormalizeTime]));

        var gameEvent = GetSingleItem(command, SqlParameters.Events);
        Assert.Equal(eventId, gameEvent.GetProperty("id").GetGuid());
        Assert.Equal("00:01:15", gameEvent.GetProperty("normalizedmatchtime").GetString());
        Assert.True(gameEvent.GetProperty("isnormalizedtimelocked").GetBoolean());
        Assert.Equal(91.5, gameEvent.GetProperty("videotimesec").GetDouble());

        var anchor = GetSingleItem(command, SqlParameters.Anchors);
        Assert.Equal(_matchId, anchor.GetProperty("matchid").GetGuid());
        Assert.Equal(_guestTeamId, anchor.GetProperty("teamid").GetGuid());
        Assert.Equal((int)TimeAnchorType.StoppageStart, anchor.GetProperty("type").GetInt32());

        var presence = GetSingleItem(command, SqlParameters.Presences);
        Assert.Equal(10, presence.GetProperty("timeinvideosec").GetDouble());
        Assert.Equal(70, presence.GetProperty("timeoutvideosec").GetDouble());

        var transaction = Assert.Single(Connection.Transactions);
        Assert.True(transaction.IsCommitted);
        Assert.False(transaction.IsRolledBack);
    }

    /// <summary>
    /// Verifies that omitted metadata is sent as NULL, so that the routine keeps the stored values, and that normalization runs by default.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldSendNullMetadata_WhenItIsOmitted()
    {
        // Arrange
        Connection.EnqueueResult(CreatePublishResult([], [_homeTeamId]));
        var data = new MatchStudioPublishData { TeamIds = [_homeTeamId], Events = [], Anchors = [], Presences = [] };

        // Act
        await _repository.PublishMatchStudioDataAsync(_matchId, data);

        // Assert
        var command = Assert.Single(Connection.Commands);
        Assert.Null(command.Parameters[SqlParameters.HomeScore]);
        Assert.Null(command.Parameters[SqlParameters.GuestScore]);
        Assert.Null(command.Parameters[SqlParameters.Temperature]);
        Assert.Null(command.Parameters[SqlParameters.ReviewVideoUrl]);
        Assert.True(Assert.IsType<bool>(command.Parameters[SqlParameters.NormalizeTime]));
        Assert.Equal("[]", command.Parameters[SqlParameters.Events]);
        Assert.Equal("[]", command.Parameters[SqlParameters.Anchors]);
        Assert.Equal("[]", command.Parameters[SqlParameters.Presences]);
    }

    /// <summary>
    /// Verifies that the transaction is rolled back and the error propagates when the routine returns no summary.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldRollBack_WhenPublishFails()
    {
        // Act
        await Assert.ThrowsAsync<InvalidOperationException>(
            () => _repository.PublishMatchStudioDataAsync(_matchId, CreatePublishData()));

        // Assert
        var transaction = Assert.Single(Connection.Transactions);
        Assert.True(transaction.IsRolledBack);
        Assert.False(transaction.IsCommitted);
    }

    /// <summary>
    /// Verifies that the batch synchronization sends the same JSON payloads as the publish, because both share the serialization.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldSendSamePayloadAsPublish()
    {
        // Arrange
        var data = CreatePublishData();
        Connection.EnqueueResult(CreatePublishResult([], []));

        // Act
        await _repository.PublishMatchStudioDataAsync(_matchId, data);
        await _repository.SyncMatchBatchAsync(_matchId, data.Events, data.Anchors, data.Presences);

        // Assert
        var publish = Connection.Commands[0].Parameters;
        var sync = Connection.Commands[1].Parameters;
        Assert.All(
            [SqlParameters.Events, SqlParameters.Anchors, SqlParameters.Presences],
            name => Assert.Equal(publish[name], sync[name]));
    }

    private MatchStudioPublishData CreatePublishData() => new()
    {
        TeamIds = [_homeTeamId, _guestTeamId],
        Events =
        [
            new GameEvent
            {
                Id = Guid.NewGuid(),
                EventTimestamp = Timestamp,
                NormalizedMatchTime = TimeSpan.FromSeconds(75),
                IsNormalizedTimeLocked = true,
                VideoTimeSec = 91.5
            }
        ],
        Anchors =
        [
            new TimeAnchor
            {
                Id = Guid.NewGuid(),
                MatchId = _matchId,
                TeamId = _guestTeamId,
                Type = TimeAnchorType.StoppageStart,
                Timestamp = Timestamp
            }
        ],
        Presences = [new PlayerPresence { Id = Guid.NewGuid(), TimeIn = Timestamp, TimeInVideoSec = 10, TimeOutVideoSec = 70 }],
        HomeScore = 5,
        GuestScore = 4,
        Temperature = 26.5,
        ReviewVideoUrl = ReviewVideoUrl,
        NormalizeTime = false
    };

    private MatchAnalysisContextProjection CreateContext() => new(
        _matchId, Guid.NewGuid(), "Super League", Timestamp, "M-1", "Main Pool", 24.5, 5, 4,
        _homeTeamId, "Home FC", _guestTeamId, "Guest FC",
        Guid.NewGuid(), "Water Polo", "WP",
        Guid.NewGuid(), true, 4, 8, "25x20 sq.m.", 16, 15, 7,
        "<svg>playground</svg>", null, 25m, 20m, 3, ReviewVideoUrl);

    private static MatchAnalysisLineupProjection CreatePlayer(int number) =>
        new(Guid.NewGuid(), Guid.NewGuid(), $"First{number}", $"Last{number}", number, Guid.NewGuid(), "Driver", "D", number == 1);

    /// <summary>
    /// Reads the team identifiers of a command. Dapper expands an array into numbered parameters on every connection
    /// other than Npgsql, where it is sent as one <c>uuid[]</c> parameter.
    /// </summary>
    private static IEnumerable<object?> GetTeamIds(RecordingDbConnection.RecordedCommand command) =>
        command.Parameters
            .Where(p => p.Key.StartsWith(SqlParameters.TeamIds, StringComparison.Ordinal))
            .Select(p => p.Value);

    private static JsonElement GetSingleItem(RecordingDbConnection.RecordedCommand command, string parameterName)
    {
        using var document = JsonDocument.Parse((string)command.Parameters[parameterName]!);
        return Assert.Single(document.RootElement.EnumerateArray().ToList()).Clone();
    }

    private static DataTable CreatePublishResult(Guid[] eventIds, Guid[] normalizedTeamIds)
    {
        var table = new DataTable();
        table.Columns.Add(nameof(MatchStudioPublishProjection.SyncedEventIds), typeof(Guid[]));
        table.Columns.Add(nameof(MatchStudioPublishProjection.SyncedAnchorIds), typeof(Guid[]));
        table.Columns.Add(nameof(MatchStudioPublishProjection.SyncedPresenceIds), typeof(Guid[]));
        table.Columns.Add(nameof(MatchStudioPublishProjection.NormalizedTeamIds), typeof(Guid[]));
        table.Columns.Add(nameof(MatchStudioPublishProjection.HomeScore), typeof(int));
        table.Columns.Add(nameof(MatchStudioPublishProjection.GuestScore), typeof(int));
        table.Columns.Add(nameof(MatchStudioPublishProjection.ReviewVideoUrl), typeof(string));
        table.Rows.Add(eventIds, Array.Empty<Guid>(), Array.Empty<Guid>(), normalizedTeamIds, 5, DBNull.Value, ReviewVideoUrl);

        return table;
    }

    /// <summary>
    /// Converts a positional record to a single-row result set whose columns match the record constructor.
    /// </summary>
    private static DataTable ToTable<T>(T row) where T : notnull
    {
        var parameters = typeof(T).GetConstructors(BindingFlags.Public | BindingFlags.Instance)
            .Single(c => c.GetParameters().Length > 1)
            .GetParameters();
        var table = new DataTable();
        foreach (var parameter in parameters)
        {
            table.Columns.Add(parameter.Name, Nullable.GetUnderlyingType(parameter.ParameterType) ?? parameter.ParameterType);
        }

        table.Rows.Add([.. parameters.Select(p => typeof(T).GetProperty(p.Name!)!.GetValue(row) ?? DBNull.Value)]);

        return table;
    }
}