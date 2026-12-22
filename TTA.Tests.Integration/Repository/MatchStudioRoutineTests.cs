using Dapper;
using FluentAssertions;
using Npgsql;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the match studio routines: the shape of <c>public.get_match_studio_context</c> and the guards of
/// <c>public.publish_match_studio_data</c> that the API validation prevents from being reached over HTTP.
/// </summary>
public class MatchStudioRoutineTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private const int ContextColumnCount = 30;
    private static readonly TimeSpan BlockedPublishTimeout = TimeSpan.FromSeconds(20);
    private static readonly TimeSpan PollingInterval = TimeSpan.FromMilliseconds(50);

    private readonly MatchRepository _repository = new(fixture.ConnectionFactory);

    /// <summary>
    /// Verifies that the studio context returns exactly the row of the analysis context, whichever team is tracked there.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioContext_ShouldMatchAnalysisContext()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        const string analysisSql = "SELECT to_jsonb(c)::text FROM public.get_match_analysis_context(@MatchId, @teamId) c";

        // Act
        var (studio, columnCount) = await conn.QuerySingleAsync<(string, int)>(@"
            SELECT to_jsonb(c)::text, (SELECT COUNT(*)::INT FROM jsonb_object_keys(to_jsonb(c)))
            FROM public.get_match_studio_context(@MatchId) c", new { seeded.MatchId });

        // Assert
        columnCount.Should().Be(ContextColumnCount);
        studio.Should().Be(await conn.QuerySingleAsync<string>(analysisSql, new { seeded.MatchId, teamId = seeded.HomeTeamId }));
        studio.Should().Be(await conn.QuerySingleAsync<string>(analysisSql, new { seeded.MatchId, teamId = seeded.GuestTeamId }));
    }

    /// <summary>
    /// Verifies that the repository returns no snapshot for an unknown match.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshotAsync_ShouldReturnNull_WhenMatchDoesNotExist()
    {
        // Act
        var result = await _repository.GetMatchStudioSnapshotAsync(Guid.NewGuid());

        // Assert
        result.Should().BeNull();
    }

    /// <summary>
    /// Verifies that invalid team collections are rejected with SQLSTATE P0001.
    /// </summary>
    /// <param name="useNullArray">Whether the array itself is NULL.</param>
    /// <param name="homeCount">How many times the home team is listed.</param>
    /// <param name="nullCount">How many NULL elements are listed.</param>
    [Theory]
    [InlineData(true, 0, 0)]
    [InlineData(false, 0, 0)]
    [InlineData(false, 1, 1)]
    [InlineData(false, 2, 0)]
    public async Task PublishMatchStudioData_ShouldRaiseP0001_WhenTeamsAreInvalid(bool useNullArray, int homeCount, int nullCount)
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        Guid?[]? teamIds = useNullArray
            ? null
            : [.. Enumerable.Repeat<Guid?>(seed.HomeTeamId, homeCount), .. Enumerable.Repeat<Guid?>(null, nullCount)];
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var act = () => conn.ExecuteAsync(
            "SELECT * FROM public.publish_match_studio_data(@MatchId, @teamIds::uuid[])", new { seed.MatchId, teamIds });

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(PostgresErrorCodes.RaiseException);
    }

    /// <summary>
    /// Verifies that incomplete and negative scores are rejected with SQLSTATE P0001 and leave the stored timeline untouched.
    /// </summary>
    /// <param name="homeScore">The home team score.</param>
    /// <param name="guestScore">The guest team score.</param>
    [Theory]
    [InlineData(1, null)]
    [InlineData(null, 1)]
    [InlineData(-1, 1)]
    [InlineData(1, -1)]
    public async Task PublishMatchStudioDataAsync_ShouldRaiseP0001_WhenScoresAreInvalid(int? homeScore, int? guestScore)
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await new GameEventRepository(Fixture.ConnectionFactory).UpsertAsync(seed.MatchId, [seed.CreateEvent(10)]);
        var before = await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory);

        // Act
        var act = () => _repository.PublishMatchStudioDataAsync(
            seed.MatchId, CreateEmptyPublish(seed.HomeTeamId) with { HomeScore = homeScore, GuestScore = guestScore });

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(PostgresErrorCodes.RaiseException);
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory)).Should().Equal(before);
    }

    /// <summary>
    /// Verifies that a missing match is reported with SQLSTATE P0002 before any other rule is checked.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldRaiseP0002_WhenMatchDoesNotExist()
    {
        // Act
        var act = () => _repository.PublishMatchStudioDataAsync(Guid.NewGuid(), CreateEmptyPublish());

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(PostgresErrorCodes.NoDataFound);
    }

    /// <summary>
    /// Verifies that an anchor of another match is rejected although its team is published.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldRaiseP0001_WhenAnchorReferencesAnotherMatch()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var anchor = seed.CreateAnchor(seed.HomeTeamId, DataAccess.Enums.TimeAnchorType.PeriodStart, 0);
        anchor.MatchId = Guid.NewGuid();

        // Act
        var act = () => _repository.PublishMatchStudioDataAsync(
            seed.MatchId, CreateEmptyPublish(seed.HomeTeamId) with { Anchors = [anchor] });

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(PostgresErrorCodes.RaiseException);
    }

    /// <summary>
    /// Verifies that a publish waits for a concurrent writer that holds the match and then replaces the rows committed by it,
    /// instead of deleting only the rows that were visible before.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldReplaceRowsOfConcurrentWriter_WhenMatchIsLocked()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await using var writer = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await writer.OpenAsync();
        await using var transaction = await writer.BeginTransactionAsync();
        await writer.ExecuteAsync("SELECT id FROM public.matches WHERE id = @MatchId FOR UPDATE", new { seed.MatchId }, transaction);
        await writer.ExecuteAsync(@"
            INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp)
            VALUES (@id, @MatchId, @HomeTeamId, 1, 0, @PeriodStart)",
            new { id = Guid.NewGuid(), seed.MatchId, seed.HomeTeamId, MatchTimelineSeed.PeriodStart }, transaction);

        // Act
        var publish = _repository.PublishMatchStudioDataAsync(
            seed.MatchId, CreateEmptyPublish(seed.HomeTeamId) with { NormalizeTime = false });
        await WaitUntilBlockedByAsync(writer.ProcessID);
        await transaction.CommitAsync();
        await publish;

        // Assert
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.HomeTeamId)).Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that a publish cannot take over an event of the unpublished team that is committed with the same identifier
    /// after the publish has checked the identifiers but before it writes them.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldRaiseP0001_WhenUnpublishedTeamCommitsSameEventIdConcurrently()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var gameEvent = seed.CreateEvent(10);
        const string insertSql = @"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, isleadtogoal, createdat)
            VALUES (@Id, @GuestLineupId, @EventDefinitionId, 1, @PeriodStart, FALSE, @PeriodStart)";

        // Act & Assert
        await AssertConcurrentTakeoverIsRejectedAsync(
            seed,
            insertSql,
            new { gameEvent.Id, seed.GuestLineupId, seed.EventDefinitionId, MatchTimelineSeed.PeriodStart },
            CreateEmptyPublish(seed.HomeTeamId) with { Events = [gameEvent], NormalizeTime = false });
    }

    /// <summary>
    /// Verifies that a publish cannot take over a presence of the unpublished team that is committed with the same identifier
    /// after the publish has checked the identifiers but before it writes them.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudioDataAsync_ShouldRaiseP0001_WhenUnpublishedTeamCommitsSamePresenceIdConcurrently()
    {
        // Arrange
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var presence = seed.CreatePresence();
        const string insertSql = @"
            INSERT INTO public.playerpresences (id, matchlineupid, periodnumber, timein)
            VALUES (@Id, @GuestLineupId, 1, @PeriodStart)";

        // Act & Assert
        await AssertConcurrentTakeoverIsRejectedAsync(
            seed,
            insertSql,
            new { presence.Id, seed.GuestLineupId, MatchTimelineSeed.PeriodStart },
            CreateEmptyPublish(seed.HomeTeamId) with { Presences = [presence], NormalizeTime = false });
    }

    /// <summary>
    /// Inserts a guest row in an open transaction, starts a home publish that reuses its identifier, commits the guest row
    /// once the publish waits for it, and verifies that the publish fails and only the guest row is stored.
    /// </summary>
    private async Task AssertConcurrentTakeoverIsRejectedAsync(
        MatchTimelineSeed seed, string insertGuestRowSql, object guestRow, MatchStudioPublishData homePublish)
    {
        await using var writer = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await writer.OpenAsync();
        await using var transaction = await writer.BeginTransactionAsync();
        await writer.ExecuteAsync(insertGuestRowSql, guestRow, transaction);

        var publish = _repository.PublishMatchStudioDataAsync(seed.MatchId, homePublish);
        await WaitUntilBlockedByAsync(writer.ProcessID);
        await transaction.CommitAsync();
        var act = () => publish;

        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be(PostgresErrorCodes.RaiseException);
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.GuestTeamId)).Should().ContainSingle();
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.HomeTeamId)).Should().BeEmpty();
    }

    private async Task WaitUntilBlockedByAsync(int blockingProcessId)
    {
        using var timeout = new CancellationTokenSource(BlockedPublishTimeout);
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        while (!await conn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity a WHERE @blockingProcessId = ANY(pg_blocking_pids(a.pid)))",
            new { blockingProcessId }))
        {
            await Task.Delay(PollingInterval, timeout.Token);
        }
    }

    private static MatchStudioPublishData CreateEmptyPublish(params Guid[] teamIds) =>
        new() { TeamIds = teamIds, Events = [], Anchors = [], Presences = [] };
}