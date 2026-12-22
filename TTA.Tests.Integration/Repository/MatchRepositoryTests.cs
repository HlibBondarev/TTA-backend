using Dapper;
using FluentAssertions;
using System.Data.Common;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;
using TTA.Tests.Integration.Repository.Auth;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for <see cref="MatchRepository"/> using a real database container.
/// Verifies SQL function calls, data mapping, and referential integrity constraints.
/// </summary>
public class MatchRepositoryTests : BaseIntegrationTest
{
    private readonly MatchRepository _repository;

    /// <summary>
    /// Initializes a new instance of the <see cref="MatchRepositoryTests"/> class with the database fixture.
    /// </summary>
    /// <param name="fixture">The database test container fixture.</param>
    public MatchRepositoryTests(DatabaseFixture fixture) : base(fixture)
    {
        _repository = new MatchRepository(fixture.ConnectionFactory);
    }

    private static readonly string[] ExpectedMatchNumbers = { "M-01", "M-02" };

    #region UpsertMatchAsync Tests

    /// <summary>
    /// Verifies that a new match is correctly persisted when all foreign keys (Tournament, Teams) exist.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UpsertMatchAsync_ShouldPersistNewMatch_WhenDataIsValid()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);

        // Act
        var result = await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.Id.Should().Be(match.Id);
        result.HomeTeamId.Should().Be(context.HomeTeamId);
    }

    /// <summary>
    /// Verifies that updating an existing match (e.g., recording a score) updates the database correctly.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UpsertMatchAsync_ShouldUpdateScores_WhenMatchExists()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Act
        match.HomeScore = 3;
        match.GuestScore = 1;
        match.Temperature = 22.5;
        var result = await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Assert
        result.HomeScore.Should().Be(3);
        result.Temperature.Should().Be(22.5);

        var fromDb = await _repository.GetByIdAsync(match.Id, CancellationToken.None);
        fromDb!.HomeScore.Should().Be(3);
    }

    /// <summary>
    /// Verifies that matches created through <c>upsert_match</c> (official scheduling) have no Quick Match creator,
    /// even when the model carries one.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UpsertMatchAsync_ShouldNotRecordCreator_ForScheduledMatch()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        match.CreatedByUserId = "auth0|spoofed-creator";

        // Act
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Assert
        var fromDb = await _repository.GetByIdAsync(match.Id, CancellationToken.None);
        fromDb!.CreatedByUserId.Should().BeNull();
    }

    #endregion

    #region Retrieval Tests

    /// <summary>
    /// Verifies that GetMatchByIdWithDetailsAsync returns dynamic object with joined team names.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetMatchByIdWithDetailsAsync_ShouldReturnJoinedData()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Act
        var result = await _repository.GetMatchByIdWithDetailsAsync(match.Id, CancellationToken.None);

        // Assert
        ((Guid)result!.id).Should().Be(match.Id);
        ((string)result!.hometeamname).Should().NotBeNullOrEmpty();
        ((string)result!.tournamentname).Should().NotBeNullOrEmpty();
    }

    /// <summary>
    /// Verifies that GetByTournamentIdAsync correctly filters matches by the specified tournament ID.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetByTournamentIdAsync_ShouldReturnOnlyMatchesInTargetTournament()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId, "M-01");
        var match2 = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId, "M-02");

        await _repository.UpsertMatchAsync(match1, CancellationToken.None);
        await _repository.UpsertMatchAsync(match2, CancellationToken.None);

        var noiseContext = await SeedMatchEnvironmentAsync();
        var noiseMatch = CreateMatchModel(noiseContext.TournamentId, noiseContext.HomeTeamId, noiseContext.GuestTeamId, "NOISE-01");
        await _repository.UpsertMatchAsync(noiseMatch, CancellationToken.None);

        // Act
        var rawResults = await _repository.GetByTournamentIdAsync(context.TournamentId, CancellationToken.None);
        var resultsList = rawResults.ToList();

        // Assert
        resultsList.Should().HaveCount(2, "matches from other tournaments must be excluded from the result");

        foreach (dynamic item in resultsList)
        {
            ((Guid)item.tournamentid).Should().Be(context.TournamentId);
        }

        var matchNumbers = resultsList.Select(x => (string)x.matchnumber).ToList();

        matchNumbers.Should().Contain(ExpectedMatchNumbers);
        matchNumbers.Should().NotContain("NOISE-01");
    }

    #endregion

    #region CreateQuickMatchAsync Tests

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CreateQuickMatchAsync"/> creates the match on top of the seeded sandbox
    /// (seeded JIT tournament and teams), automatically tracks the home team for the requesting user
    /// based on the isGuestTeam flag, and that the referenced tournament has the isjit flag set to true.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldUseSeededSandboxAndReturnMatchEntity()
    {
        // Arrange
        var userId = $"auth0|quickmatch-{Guid.NewGuid():N}";
        var matchId = Guid.NewGuid();
        var (sportId, configId, sandbox) = await SeedQuickMatchContextAsync(userId);

        // Act
        var result = await _repository.CreateQuickMatchAsync(matchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result!.Id.Should().Be(matchId);
        result.TournamentId.Should().Be(sandbox.TournamentId);
        result.HomeTeamId.Should().Be(sandbox.HomeTeamId);
        result.GuestTeamId.Should().Be(sandbox.GuestTeamId);
        result.ScheduledAt.Should().BeCloseTo(DateTime.UtcNow, TimeSpan.FromMinutes(1));

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        var isJitFlag = await conn.ExecuteScalarAsync<bool>(
            "SELECT isjit FROM public.tournaments WHERE id = @tId",
            new { tId = result.TournamentId });

        isJitFlag.Should().BeTrue("quick match tournament container must have isjit flag set to true");

        var isTracked = await _repository.IsMatchCatchedByUserAsync(matchId, result.HomeTeamId, userId, CancellationToken.None);
        isTracked.Should().BeTrue("quick match creation should automatically track the home team for the user when isGuestTeam is false");
    }

    /// <summary>
    /// Verifies that <c>create_quick_match</c> records the requesting user as the match creator and that
    /// recording a result through <c>upsert_match</c> never overwrites or clears it.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldRecordCreator_AndUpsertMatchShouldPreserveIt()
    {
        // Arrange
        var userId = $"auth0|quickmatch-{Guid.NewGuid():N}";
        var matchId = Guid.NewGuid();
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        // Act
        var created = await _repository.CreateQuickMatchAsync(matchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);

        var withResult = await _repository.GetByIdAsync(matchId, CancellationToken.None);
        withResult!.HomeScore = 4;
        withResult.GuestScore = 2;
        withResult.CreatedByUserId = "auth0|attacker";
        await _repository.UpsertMatchAsync(withResult, CancellationToken.None);

        // Assert
        created!.CreatedByUserId.Should().Be(userId);

        var fromDb = await _repository.GetByIdAsync(matchId, CancellationToken.None);
        fromDb!.HomeScore.Should().Be(4);
        fromDb.CreatedByUserId.Should().Be(userId, "the Quick Match creator is immutable");
    }

    /// <summary>
    /// Verifies that the sport-agnostic <c>create_quick_match</c> never creates teams, tournaments or roster entries:
    /// the row counts of these tables stay unchanged after the call.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldNotCreateTeamsTournamentsOrRosters()
    {
        // Arrange
        var userId = $"auth0|quickmatch-counts-{Guid.NewGuid():N}";
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        const string countsSql = @"
            SELECT (SELECT COUNT(*) FROM public.teams) AS teams,
                   (SELECT COUNT(*) FROM public.tournaments) AS tournaments,
                   (SELECT COUNT(*) FROM public.playerrosters) AS rosters";
        var before = await conn.QuerySingleAsync<RowCounts>(countsSql);

        // Act
        var result = await _repository.CreateQuickMatchAsync(Guid.NewGuid(), sportId, userId, configId, isGuestTeam: false, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        var after = await conn.QuerySingleAsync<RowCounts>(countsSql);
        after.Should().Be(before, "create_quick_match must only reference the seeded sandbox and never provision it");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CreateQuickMatchAsync"/> raises P0006 when no JIT sandbox tournament is seeded
    /// for the sport configuration.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldThrowP0006_WhenJitTournamentIsMissing()
    {
        // Arrange
        var userId = $"auth0|quickmatch-nojit-{Guid.NewGuid():N}";
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedUserAsync(userId, $"nojit_{Guid.NewGuid():N}@example.com", "No Sandbox User");
        await SeedSportWithConfigAsync(sportId, $"NoJitPolo_{Guid.NewGuid():N}", "NJP", configId);

        // Act
        Func<Task> act = async () => await _repository.CreateQuickMatchAsync(
            Guid.NewGuid(), sportId, userId, configId, isGuestTeam: false, CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0006");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CreateQuickMatchAsync"/> raises P0006 when one of the sandbox teams
    /// has an empty roster in the JIT tournament.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldThrowP0006_WhenTeamRosterIsEmpty()
    {
        // Arrange
        var userId = $"auth0|quickmatch-emptyroster-{Guid.NewGuid():N}";
        var (sportId, configId, sandbox) = await SeedQuickMatchContextAsync(userId);

        using (var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.ExecuteAsync(
                "DELETE FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId",
                new { tId = sandbox.TournamentId, teamId = sandbox.GuestTeamId });
        }

        // Act
        Func<Task> act = async () => await _repository.CreateQuickMatchAsync(
            Guid.NewGuid(), sportId, userId, configId, isGuestTeam: false, CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0006");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CreateQuickMatchAsync"/> raises P0005 when the configuration
    /// belongs to another sport.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldThrowP0005_WhenConfigurationBelongsToAnotherSport()
    {
        // Arrange
        var userId = $"auth0|quickmatch-mismatch-{Guid.NewGuid():N}";
        var (sportId, _, _) = await SeedQuickMatchContextAsync(userId);
        var otherSportId = Guid.NewGuid();
        var otherConfigId = Guid.NewGuid();
        await SeedSportWithConfigAsync(otherSportId, $"OtherPolo_{Guid.NewGuid():N}", "OTP", otherConfigId);

        // Act
        Func<Task> act = async () => await _repository.CreateQuickMatchAsync(
            Guid.NewGuid(), sportId, userId, otherConfigId, isGuestTeam: false, CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0005");
    }

    /// <summary>
    /// Verifies that JIT garbage collection during quick match creation does not purge an empty match
    /// if another user is also tracking it.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldNotPurgeEmptyMatch_WhenTrackedByAnotherUser()
    {
        // Arrange
        var user1Id = $"auth0|user1-{Guid.NewGuid():N}";
        var user2Id = $"auth0|user2-{Guid.NewGuid():N}";
        var sharedMatchId = Guid.NewGuid();
        var newMatchId = Guid.NewGuid();

        var (sportId, configId, _) = await SeedQuickMatchContextAsync(user1Id);
        await SeedUserAsync(user2Id, $"user2_{Guid.NewGuid():N}@example.com", "User Two");

        var sharedMatch = await _repository.CreateQuickMatchAsync(sharedMatchId, sportId, user1Id, configId, isGuestTeam: false, CancellationToken.None);
        sharedMatch.Should().NotBeNull();

        await _repository.CatchMatchAsync(sharedMatchId, sharedMatch!.HomeTeamId, user2Id, CancellationToken.None);

        // Act
        var newMatch = await _repository.CreateQuickMatchAsync(newMatchId, sportId, user1Id, configId, isGuestTeam: false, CancellationToken.None);
        newMatch.Should().NotBeNull();

        // Assert
        using var checkConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await checkConn.OpenAsync();

        var matchExists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
            new { matchId = sharedMatchId });

        var user2TrackingExists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.usertrackedmatches WHERE matchid = @matchId AND userid = @userId)",
            new { matchId = sharedMatchId, userId = user2Id });

        matchExists.Should().BeTrue("shared empty match must not be purged when tracked by another user");
        user2TrackingExists.Should().BeTrue("second user's tracking link must remain intact");
    }

    /// <summary>
    /// Verifies that JIT garbage collection during quick match creation successfully purges
    /// an orphan empty match belonging to the user when it has no game events and no time anchors.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldPurgeOrphanEmptyMatch_WhenNoEventsOrAnchorsExist()
    {
        // Arrange
        var userId = $"auth0|user-gc-{Guid.NewGuid():N}";
        var orphanMatchId = Guid.NewGuid();
        var newMatchId = Guid.NewGuid();
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        var orphanMatch = await _repository.CreateQuickMatchAsync(orphanMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        orphanMatch.Should().NotBeNull();

        using (var preCheckConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await preCheckConn.OpenAsync();

            var existsBefore = await preCheckConn.ExecuteScalarAsync<bool>(
                "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
                new { matchId = orphanMatchId });

            existsBefore.Should().BeTrue("orphan match should exist before triggering JIT GC");
        }

        // Act
        var newMatch = await _repository.CreateQuickMatchAsync(newMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        newMatch.Should().NotBeNull();

        // Assert
        using var checkConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await checkConn.OpenAsync();

        var matchExists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
            new { matchId = orphanMatchId });

        matchExists.Should().BeFalse("orphan empty match with no game events or time anchors must be purged by JIT GC");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CreateQuickMatchAsync"/> automatically tracks the guest team
    /// instead of the home team for the requesting user when <c>isGuestTeam</c> is set to <c>true</c>.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldTrackGuestTeam_WhenIsGuestTeamIsTrue()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var userId = $"auth0|quickmatch-guest-{Guid.NewGuid():N}";
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        // Act
        var result = await _repository.CreateQuickMatchAsync(matchId, sportId, userId, configId, isGuestTeam: true, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result!.Id.Should().Be(matchId);

        var isGuestTracked = await _repository.IsMatchCatchedByUserAsync(matchId, result.GuestTeamId, userId, CancellationToken.None);
        var isHomeTracked = await _repository.IsMatchCatchedByUserAsync(matchId, result.HomeTeamId, userId, CancellationToken.None);

        isGuestTracked.Should().BeTrue("quick match creation should automatically track the guest team when isGuestTeam is true");
        isHomeTracked.Should().BeFalse("home team should not be tracked when isGuestTeam is true");
    }

    /// <summary>
    /// Verifies that JIT garbage collection during quick match creation does not purge
    /// a quick match if it contains time anchors.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldNotPurgeMatch_WhenTimeAnchorsExist()
    {
        // Arrange
        var userId = $"auth0|user-anchors-{Guid.NewGuid():N}";
        var firstMatchId = Guid.NewGuid();
        var secondMatchId = Guid.NewGuid();
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        var firstMatch = await _repository.CreateQuickMatchAsync(firstMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        firstMatch.Should().NotBeNull();

        using (var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.OpenAsync();
            await conn.ExecuteAsync(@"
                INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp)
                SELECT @id, m.id, m.hometeamid, 1, 0, NOW() FROM public.matches m WHERE m.id = @matchId",
                new { id = Guid.NewGuid(), matchId = firstMatchId });
        }

        // Act
        var secondMatch = await _repository.CreateQuickMatchAsync(secondMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        secondMatch.Should().NotBeNull();

        // Assert
        using var checkConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await checkConn.OpenAsync();

        var firstMatchExists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
            new { matchId = firstMatchId });

        firstMatchExists.Should().BeTrue("a match with time anchors must not be purged by JIT GC");
    }

    /// <summary>
    /// Verifies that JIT garbage collection during quick match creation DOES NOT purge an empty
    /// ordinary tournament match even if it is tracked by the user and has no events or anchors.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldNotPurgeOrdinaryMatch_WhenEmptyAndTracked()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var ordinaryMatch = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId, "ORD-EMPTY");
        await _repository.UpsertMatchAsync(ordinaryMatch, CancellationToken.None);

        var userId = $"auth0|user-gc-ordinary-{Guid.NewGuid():N}";
        await SeedUserAsync(userId, $"usergc_ord_{Guid.NewGuid():N}@example.com", "GC Ordinary User");

        await _repository.CatchMatchAsync(ordinaryMatch.Id, context.HomeTeamId, userId, CancellationToken.None);

        var newMatchId = Guid.NewGuid();
        var quickSportId = Guid.NewGuid();
        var quickConfigId = Guid.NewGuid();

        await SeedSportWithConfigAsync(quickSportId, $"QuickPolo_{Guid.NewGuid():N}", "QP", quickConfigId);
        await SeedQuickMatchSandboxAsync(quickSportId, quickConfigId);

        // Act
        var quickMatch = await _repository.CreateQuickMatchAsync(newMatchId, quickSportId, userId, quickConfigId, isGuestTeam: false, CancellationToken.None);
        quickMatch.Should().NotBeNull();

        // Assert
        using var checkConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await checkConn.OpenAsync();

        var matchExists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
            new { matchId = ordinaryMatch.Id });

        matchExists.Should().BeTrue("ordinary tournament matches must never be purged by JIT GC during quick match creation");
    }

    /// <summary>
    /// Verifies that JIT garbage collection purges an empty quick match based strictly on the isjit flag,
    /// and that the seeded JIT tournament container is consistently reused even if its name was changed.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CreateQuickMatchAsync_ShouldPurgeOrphanMatch_BasedOnIsJitFlagNotTournamentName()
    {
        // Arrange
        var userId = $"auth0|user-isjit-{Guid.NewGuid():N}";
        var firstMatchId = Guid.NewGuid();
        var secondMatchId = Guid.NewGuid();
        var (sportId, configId, _) = await SeedQuickMatchContextAsync(userId);

        var firstMatch = await _repository.CreateQuickMatchAsync(
            firstMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        firstMatch.Should().NotBeNull();

        using (var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.OpenAsync();
            await conn.ExecuteAsync(
                "UPDATE public.tournaments SET name = 'Custom JIT Name' WHERE id = @tId",
                new { tId = firstMatch!.TournamentId });
        }

        // Act
        var secondMatch = await _repository.CreateQuickMatchAsync(
            secondMatchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        secondMatch.Should().NotBeNull();

        // Assert
        secondMatch!.TournamentId.Should().Be(firstMatch.TournamentId,
            "JIT tournament container must be resolved based on configurationid and isjit = true regardless of tournament name");

        using var checkConn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await checkConn.OpenAsync();

        var exists = await checkConn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.matches WHERE id = @matchId)",
            new { matchId = firstMatchId });

        exists.Should().BeFalse("JIT GC must purge orphan empty quick matches relying on isjit = true regardless of tournament name");
    }

    #endregion

    #region DeleteAsync Tests

    /// <summary>
    /// Verifies that <see cref="MatchRepository.DeleteAsync"/> deletes an existing match from the database and returns true.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task DeleteAsync_ShouldDeleteMatch_WhenMatchExists()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        // Act
        var isDeleted = await _repository.DeleteAsync(match.Id, CancellationToken.None);

        // Assert
        isDeleted.Should().BeTrue("deleting an existing match should return true");

        var deletedMatch = await _repository.GetByIdAsync(match.Id, CancellationToken.None);
        deletedMatch.Should().BeNull("the match record must no longer exist in the database");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.DeleteAsync"/> returns false when trying to delete a non-existent match.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task DeleteAsync_ShouldReturnFalse_WhenMatchDoesNotExist()
    {
        // Arrange
        var nonExistentMatchId = Guid.NewGuid();

        // Act
        var isDeleted = await _repository.DeleteAsync(nonExistentMatchId, CancellationToken.None);

        // Assert
        isDeleted.Should().BeFalse("deleting a non-existent match should return false");
    }

    #endregion

    #region Report Repository Tests

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetPlayerDetailedReportAsync"/> retrieves the chronological 
    /// list of events for a specific player match lineup entry.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetPlayerDetailedReportAsync_ShouldReturnDetailedEvents_WhenDataExists()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        Guid rosterId = rosterData.id;
        Guid positionId = rosterData.positionid;

        var targetLineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 99, @posId)",
            new { id = targetLineupId, mId = match.Id, rId = rosterId, posId = positionId });

        var sportId = await conn.ExecuteScalarAsync("SELECT sportid FROM public.tournaments WHERE id = @tId", new { tId = context.TournamentId });
        var eventDefId = Guid.NewGuid();

        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, createdat) VALUES (@id, @sId, 'Exclusion', 'EX', false, NOW())",
            new { id = eventDefId, sId = sportId });

        var eventTimestamp = DateTime.UtcNow;
        await conn.ExecuteAsync(
            "INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat) VALUES (@id, @lineupId, @defId, 1, @ts, '00:03:30', false, NOW())",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, defId = eventDefId, ts = eventTimestamp });

        // Act
        var report = (await _repository.GetPlayerDetailedReportAsync(match.Id, targetLineupId, CancellationToken.None)).ToList();

        // Assert
        report.Should().NotBeEmpty();
        report.Should().HaveCount(1);

        var detail = report[0];
        detail.MatchLineupId.Should().Be(targetLineupId);
        detail.Number.Should().Be(99);
        detail.EventName.Should().Be("Exclusion");
        detail.IsPositive.Should().BeFalse();
        detail.PeriodNumber.Should().Be(1);
        detail.NormalizedMatchTime.Should().Be(TimeSpan.FromMinutes(3.5));
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetPlayerDetailedReportAsync"/> returns player events
    /// ordered strictly ascending by EventTimestamp, resolving any cross-period conflicts.
    /// </summary>
    [Fact]
    public async Task GetPlayerDetailedReportAsync_ShouldOrderEventsStrictlyByAscendingEventTimestamp()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId, "M-REP-SORT");
        await _repository.UpsertMatchAsync(match);

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var sportId = await conn.QueryFirstAsync<Guid>(
            "SELECT sportid FROM public.tournaments WHERE id = @tourId",
            new { tourId = context.TournamentId });

        var rosterData = await conn.QueryFirstAsync<dynamic>(
            "SELECT id, positionid FROM public.playerrosters WHERE teamid = @teamId AND tournamentid = @tourId LIMIT 1",
            new { teamId = context.HomeTeamId, tourId = context.TournamentId });

        Guid rosterId = rosterData.id;
        Guid positionId = rosterData.positionid;

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @m, @r, 99, @posId)",
            new { id = lineupId, m = match.Id, r = rosterId, posId = positionId });

        var eventDefId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, createdat)
            VALUES (@id, @sportId, 'Goal', 'GL', true, NOW())",
            new { id = eventDefId, sportId });

        var baseTime = DateTime.UtcNow;

        await conn.ExecuteAsync(@"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat)
            VALUES (@id, @mlId, @edId, 2, @ts, @norm, false, NOW())",
            new { id = Guid.NewGuid(), mlId = lineupId, edId = eventDefId, ts = baseTime.AddMinutes(30), norm = TimeSpan.FromMinutes(2) });

        await conn.ExecuteAsync(@"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat)
            VALUES (@id, @mlId, @edId, 1, @ts, @norm, true, NOW())",
            new { id = Guid.NewGuid(), mlId = lineupId, edId = eventDefId, ts = baseTime, norm = TimeSpan.FromMinutes(44) });

        // Act
        var result = (await _repository.GetPlayerDetailedReportAsync(match.Id, lineupId)).ToList();

        // Assert
        result.Should().NotBeNull();
        var eventsWithData = result.Where(r => r.EventId.HasValue).ToList();
        eventsWithData.Should().HaveCount(2);

        eventsWithData[0].PeriodNumber.Should().Be(1);
        eventsWithData[0].EventTimestamp.Should().NotBeNull();
        eventsWithData[0].EventTimestamp!.Value.Should().BeCloseTo(baseTime, TimeSpan.FromMilliseconds(100));
        eventsWithData[0].IsLeadToGoal.Should().BeTrue();

        eventsWithData[1].PeriodNumber.Should().Be(2);
        eventsWithData[1].EventTimestamp.Should().NotBeNull();
        eventsWithData[1].EventTimestamp!.Value.Should().BeCloseTo(baseTime.AddMinutes(30), TimeSpan.FromMilliseconds(100));
        eventsWithData[1].IsLeadToGoal.Should().BeFalse();

        eventsWithData[0].EventTimestamp!.Value.Should().BeBefore(eventsWithData[1].EventTimestamp!.Value);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> correctly aggregates 
    /// player statistics, action counts, and play percentage for a specific team in a match.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldReturnTeamSummary_WhenDataExists()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var startTime = DateTime.UtcNow.AddMinutes(-30);
        var endTime = startTime.AddMinutes(10);

        await conn.ExecuteAsync(@"
            INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp) 
            VALUES 
            (@idStart, @matchId, @teamId, 1, 0, @startTs),
            (@idEnd, @matchId, @teamId, 1, 1, @endTs);",
            new
            {
                idStart = Guid.NewGuid(),
                idEnd = Guid.NewGuid(),
                matchId = match.Id,
                teamId = context.HomeTeamId,
                startTs = startTime,
                endTs = endTime
            });

        var matchLineupId = await conn.ExecuteScalarAsync<Guid>(
            "SELECT ml.id FROM public.matchlineups ml JOIN public.playerrosters pr ON ml.playerrosterid = pr.id WHERE ml.matchid = @matchId AND pr.teamid = @teamId LIMIT 1",
            new { matchId = match.Id, teamId = context.HomeTeamId });

        Guid targetLineupId = matchLineupId;
        if (targetLineupId == Guid.Empty)
        {
            var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
                "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
                new { tId = context.TournamentId, teamId = context.HomeTeamId });

            Guid rosterId = rosterData.id;
            Guid positionId = rosterData.positionid;

            targetLineupId = Guid.NewGuid();
            await conn.ExecuteAsync(
                "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
                new { id = targetLineupId, mId = match.Id, rId = rosterId, posId = positionId });
        }

        await conn.ExecuteAsync(
            "INSERT INTO public.playerpresences (id, matchlineupid, periodnumber, timein, timeout) VALUES (@id, @lineupId, 1, @in, @out)",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, @in = startTime, @out = endTime });

        var eventDefId = Guid.NewGuid();
        var sportId = await conn.ExecuteScalarAsync<Guid>("SELECT sportid FROM public.tournaments WHERE id = @tId", new { tId = context.TournamentId });

        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, score, createdat) VALUES (@id, @sId, 'Goal', 'G', true, 1, NOW())",
            new { id = eventDefId, sId = sportId });

        await conn.ExecuteAsync(
            "INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat) VALUES (@id, @lineupId, @defId, 1, @ts, '00:05:00', true, NOW())",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, defId = eventDefId, ts = startTime.AddMinutes(5) });

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        report.Should().NotBeEmpty();
        var playerSummary = report.FirstOrDefault(r => r.MatchLineupId == targetLineupId);
        playerSummary.Should().NotBeNull();
        playerSummary!.Scores.Should().Be(1);
        playerSummary.TotalPositiveActions.Should().Be(1);
        playerSummary.PositiveGoalLeadingActions.Should().Be(1);
        playerSummary.PlayPercentage.Should().Be(100.0);
    }

    /// <summary>
    /// Regression test: when both the home and the guest team record PeriodStart / PeriodEnd anchors for the same period
    /// at different wall-clock times, <see cref="MatchRepository.GetTeamSummaryReportAsync"/> must compute the play percentage
    /// from the target team's anchors only (no cross-team Cartesian product in the total match duration).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldComputePlayPercentageFromTeamAnchorsOnly_WhenBothTeamsHaveAnchors()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var homeStart = DateTime.UtcNow.AddHours(-3);
        var guestStart = homeStart.AddHours(1);

        // Home: 10-minute period; Guest: 20-minute period one hour later (a Cartesian product would yield 10 + 20 + 70 - 50 = 50 minutes)
        await conn.ExecuteAsync(@"
            INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp) VALUES
            (@id1, @matchId, @homeId, 1, 0, @homeStart),
            (@id2, @matchId, @homeId, 1, 1, @homeEnd),
            (@id3, @matchId, @guestId, 1, 0, @guestStart),
            (@id4, @matchId, @guestId, 1, 1, @guestEnd);",
            new
            {
                id1 = Guid.NewGuid(),
                id2 = Guid.NewGuid(),
                id3 = Guid.NewGuid(),
                id4 = Guid.NewGuid(),
                matchId = match.Id,
                homeId = context.HomeTeamId,
                guestId = context.GuestTeamId,
                homeStart,
                homeEnd = homeStart.AddMinutes(10),
                guestStart,
                guestEnd = guestStart.AddMinutes(20)
            });

        var homeLineupId = await SeedLineupWithPresenceAsync(conn, context.TournamentId, match.Id, context.HomeTeamId, homeStart, homeStart.AddMinutes(5));
        var guestLineupId = await SeedLineupWithPresenceAsync(conn, context.TournamentId, match.Id, context.GuestTeamId, guestStart, guestStart.AddMinutes(5));

        // Act
        var homeReport = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();
        var guestReport = (await _repository.GetTeamSummaryReportAsync(match.Id, context.GuestTeamId, CancellationToken.None)).ToList();

        // Assert
        homeReport.Single(r => r.MatchLineupId == homeLineupId).PlayPercentage.Should().Be(50.0, "5 of the home team's 10 minutes");
        guestReport.Single(r => r.MatchLineupId == guestLineupId).PlayPercentage.Should().Be(25.0, "5 of the guest team's 20 minutes");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> computes the play percentage on the normalized
    /// clean-time basis, unaffected by unequal stoppages across periods: period 1 has 10 active minutes without stoppage,
    /// period 2 has 10 active minutes around a 30-minute stoppage. The player plays the whole of period 1 and the first
    /// half (5 active minutes) of period 2: (45 + 22.5) / (2 * 45) = 75% (the wall-clock ratio would be 900 / 3000 = 30%).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldComputePlayPercentageOnCleanTimeBasis_WhenStoppagesAreUnequalAcrossPeriods()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);
        var secondStart = start.AddMinutes(20);

        await InsertSummaryAnchorsAsync(conn, match.Id, context.HomeTeamId, 1,
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, start),
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd, start.AddMinutes(10)));
        await InsertSummaryAnchorsAsync(conn, match.Id, context.HomeTeamId, 2,
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, secondStart),
            (TTA.DataAccess.Enums.TimeAnchorType.StoppageStart, secondStart.AddMinutes(5)),
            (TTA.DataAccess.Enums.TimeAnchorType.StoppageEnd, secondStart.AddMinutes(35)),
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd, secondStart.AddMinutes(40)));

        var lineupId = await SeedLineupWithPresenceAsync(conn, context.TournamentId, match.Id, context.HomeTeamId, start, start.AddMinutes(10));
        await InsertPresenceAsync(conn, lineupId, 2, secondStart, secondStart.AddMinutes(5));

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        report.Single(r => r.MatchLineupId == lineupId).PlayPercentage.Should().Be(75.0);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> caps an unclosed presence (timeout IS NULL)
    /// of a finished period at the PeriodEnd anchor, so the play percentage stays at 100% instead of growing against the
    /// current time, and that the period's stoppage is excluded.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldCapOpenPresenceAtPeriodEnd_WhenPeriodIsFinished()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        // 3 + 5 = 8 active minutes around a 17-minute stoppage
        await InsertSummaryAnchorsAsync(conn, match.Id, context.HomeTeamId, 1,
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, start),
            (TTA.DataAccess.Enums.TimeAnchorType.StoppageStart, start.AddMinutes(3)),
            (TTA.DataAccess.Enums.TimeAnchorType.StoppageEnd, start.AddMinutes(20)),
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd, start.AddMinutes(25)));

        var lineupId = await SeedLineupWithPresenceAsync(conn, context.TournamentId, match.Id, context.HomeTeamId, start, null);

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        report.Single(r => r.MatchLineupId == lineupId).PlayPercentage.Should().Be(100.0);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> returns a 0 play percentage (no division by
    /// zero) when the team's anchors contain no valid active segment (an unpaired PeriodStart -> StoppageEnd timeline).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldReturnZeroPlayPercentage_WhenTeamHasNoValidActiveSegment()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);

        await InsertSummaryAnchorsAsync(conn, match.Id, context.HomeTeamId, 1,
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, start),
            (TTA.DataAccess.Enums.TimeAnchorType.StoppageEnd, start.AddMinutes(5)));

        var lineupId = await SeedLineupWithPresenceAsync(conn, context.TournamentId, match.Id, context.HomeTeamId, start, start.AddMinutes(5));

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        report.Single(r => r.MatchLineupId == lineupId).PlayPercentage.Should().Be(0.0);
    }

    /// <summary>
    /// Inserts time anchors of the given period for a team perspective of a match.
    /// </summary>
    private static async Task InsertSummaryAnchorsAsync(
        DbConnection conn,
        Guid matchId,
        Guid teamId,
        int periodNumber,
        params (TTA.DataAccess.Enums.TimeAnchorType Type, DateTime Timestamp)[] anchors)
    {
        foreach (var (type, timestamp) in anchors)
        {
            await conn.ExecuteAsync(
                "INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp) VALUES (@id, @matchId, @teamId, @periodNumber, @type, @timestamp)",
                new { id = Guid.NewGuid(), matchId, teamId, periodNumber, type = (int)type, timestamp });
        }
    }

    /// <summary>
    /// Inserts a player presence for a lineup entry and period.
    /// </summary>
    private static async Task InsertPresenceAsync(DbConnection conn, Guid lineupId, int periodNumber, DateTime timeIn, DateTime? timeOut)
    {
        await conn.ExecuteAsync(
            "INSERT INTO public.playerpresences (id, matchlineupid, periodnumber, timein, timeout) VALUES (@id, @lineupId, @periodNumber, @timeIn, @timeOut)",
            new { id = Guid.NewGuid(), lineupId, periodNumber, timeIn, timeOut });
    }

    /// <summary>
    /// Seeds a match lineup entry for the first rostered player of a team together with a single period 1 presence.
    /// </summary>
    /// <returns>The created match lineup identifier.</returns>
    private static async Task<Guid> SeedLineupWithPresenceAsync(
        DbConnection conn,
        Guid tournamentId,
        Guid matchId,
        Guid teamId,
        DateTime timeIn,
        DateTime? timeOut)
    {
        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = tournamentId, teamId });

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupId, mId = matchId, rId = rosterData.id, posId = rosterData.positionid });

        await InsertPresenceAsync(conn, lineupId, 1, timeIn, timeOut);

        return lineupId;
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> correctly aggregates 
    /// player statistics, separating scored goals (ispositive = true) from conceded goals (ispositive = false),
    /// and accurately counting positive and negative goal-leading actions.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldDistinguishScoredAndConcededGoalsAndTrackGoalLeadingActions()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var startTime = DateTime.UtcNow.AddMinutes(-30);
        var endTime = startTime.AddMinutes(10);

        await conn.ExecuteAsync(@"
            INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp) 
            VALUES 
            (@idStart, @matchId, @teamId, 1, 0, @startTs),
            (@idEnd, @matchId, @teamId, 1, 1, @endTs);",
            new
            {
                idStart = Guid.NewGuid(),
                idEnd = Guid.NewGuid(),
                matchId = match.Id,
                teamId = context.HomeTeamId,
                startTs = startTime,
                endTs = endTime
            });

        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        var targetLineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 1, @posId)",
            new { id = targetLineupId, mId = match.Id, rId = rosterData.id, posId = rosterData.positionid });

        await conn.ExecuteAsync(
            "INSERT INTO public.playerpresences (id, matchlineupid, periodnumber, timein, timeout) VALUES (@id, @lineupId, 1, @in, @out)",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, @in = startTime, @out = endTime });

        var sportId = await conn.ExecuteScalarAsync<Guid>("SELECT sportid FROM public.tournaments WHERE id = @tId", new { tId = context.TournamentId });

        var positiveGoalDefId = Guid.NewGuid();
        var negativeGoalDefId = Guid.NewGuid();
        var badPassDefId = Guid.NewGuid();

        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, score, createdat) VALUES 
            (@gPosId, @sId, 'Goal', 'G', true, 1, NOW()),
            (@gNegId, @sId, 'Goal', 'GC', false, 1, NOW()),
            (@bpId, @sId, 'Bad Pass', 'BP', false, 0, NOW());",
            new { gPosId = positiveGoalDefId, gNegId = negativeGoalDefId, bpId = badPassDefId, sId = sportId });

        await conn.ExecuteAsync(
            "INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat) VALUES (@id, @lineupId, @defId, 1, @ts, '00:02:00', true, NOW())",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, defId = positiveGoalDefId, ts = startTime.AddMinutes(2) });

        await conn.ExecuteAsync(
            "INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat) VALUES (@id, @lineupId, @defId, 1, @ts, '00:05:00', false, NOW())",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, defId = negativeGoalDefId, ts = startTime.AddMinutes(5) });

        await conn.ExecuteAsync(
            "INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, normalizedmatchtime, isleadtogoal, createdat) VALUES (@id, @lineupId, @defId, 1, @ts, '00:07:00', true, NOW())",
            new { id = Guid.NewGuid(), lineupId = targetLineupId, defId = badPassDefId, ts = startTime.AddMinutes(7) });

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        report.Should().NotBeEmpty();
        var playerSummary = report.FirstOrDefault(r => r.MatchLineupId == targetLineupId);
        playerSummary.Should().NotBeNull();

        playerSummary!.Scores.Should().Be(1, "only positive events should contribute their score to Scores");
        playerSummary.PositiveGoalLeadingActions.Should().Be(1, "positive goal event with isleadtogoal = true");
        playerSummary.NegativeGoalLeadingActions.Should().Be(1, "bad pass event with isleadtogoal = true");
        playerSummary.TotalPositiveActions.Should().Be(1);
        playerSummary.TotalNegativeActions.Should().Be(2, "includes 1 conceded goal and 1 bad pass");
        playerSummary.PlayPercentage.Should().Be(100.0);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> preserves the full <see cref="long"/> total
    /// without integer overflow when two individually valid positive <see cref="int"/> event scores sum past <see cref="int.MaxValue"/>.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetTeamSummaryReportAsync_ShouldReturnFullBigIntTotal_WhenPositiveScoresExceedInt32MaxValue()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        var targetLineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 12, @posId)",
            new { id = targetLineupId, mId = match.Id, rId = rosterData.id, posId = rosterData.positionid });

        var sportId = await conn.ExecuteScalarAsync<Guid>(
            "SELECT sportid FROM public.tournaments WHERE id = @tId",
            new { tId = context.TournamentId });

        var firstHighScoreDefId = Guid.NewGuid();
        var secondHighScoreDefId = Guid.NewGuid();
        const int firstScore = 1_500_000_000;
        const int secondScore = 1_600_000_000;
        const long expectedTotalScore = (long)firstScore + secondScore;

        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, score, createdat) VALUES 
            (@def1, @sId, 'High Score Action 1', 'HS1', true, @score1, NOW()),
            (@def2, @sId, 'High Score Action 2', 'HS2', true, @score2, NOW());",
            new { def1 = firstHighScoreDefId, def2 = secondHighScoreDefId, sId = sportId, score1 = firstScore, score2 = secondScore });

        var eventTime = DateTime.UtcNow;
        await conn.ExecuteAsync(@"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, isleadtogoal, createdat) VALUES 
            (@e1, @lineupId, @def1, 1, @ts1, false, NOW()),
            (@e2, @lineupId, @def2, 1, @ts2, false, NOW());",
            new { e1 = Guid.NewGuid(), e2 = Guid.NewGuid(), lineupId = targetLineupId, def1 = firstHighScoreDefId, def2 = secondHighScoreDefId, ts1 = eventTime, ts2 = eventTime.AddSeconds(10) });

        // Act
        var report = (await _repository.GetTeamSummaryReportAsync(match.Id, context.HomeTeamId, CancellationToken.None)).ToList();

        // Assert
        var playerSummary = report.FirstOrDefault(r => r.MatchLineupId == targetLineupId);
        playerSummary.Should().NotBeNull();
        playerSummary!.Scores.Should().Be(expectedTotalScore);
        playerSummary.TotalPositiveActions.Should().Be(2);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> ignores system and custom team events in every
    /// counter (even goal-leading or scoring ones) while keeping the player's personal actions and play percentage.
    /// </summary>
    /// <param name="isCustom">Whether the team event is a user-owned definition instead of a system one.</param>
    /// <param name="isPositive">The polarity of the team event.</param>
    /// <param name="score">The score value of the team event.</param>
    /// <param name="isLeadToGoal">Whether the recorded team event is flagged as goal-leading.</param>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Theory]
    [InlineData(false, true, 0, false)]
    [InlineData(false, true, 0, true)]
    [InlineData(true, true, 5, true)]
    [InlineData(true, false, 3, true)]
    public async Task GetTeamSummaryReportAsync_ShouldExcludeTeamEvents_FromPlayerCounters(
        bool isCustom, bool isPositive, int score, bool isLeadToGoal)
    {
        // Arrange
        var scenario = await SeedTeamEventScenarioAsync(
            new ReportEventSeed(isCustom, isPositive, score, isLeadToGoal), includePersonalEvents: true);

        // Act
        var report = await _repository.GetTeamSummaryReportAsync(scenario.MatchId, scenario.TeamId, CancellationToken.None);

        // Assert
        var player = report.Should().ContainSingle(r => r.MatchLineupId == scenario.LineupId).Subject;
        player.Scores.Should().Be(1);
        player.TotalPositiveActions.Should().Be(1);
        player.TotalNegativeActions.Should().Be(1);
        player.PositiveGoalLeadingActions.Should().Be(1);
        player.NegativeGoalLeadingActions.Should().Be(1);
        player.PlayPercentage.Should().Be(50.0);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetTeamSummaryReportAsync"/> still returns a player whose only recorded event
    /// is a team event, with zero counters and an unaffected play percentage.
    /// </summary>
    /// <param name="isCustom">Whether the team event is a user-owned definition instead of a system one.</param>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GetTeamSummaryReportAsync_ShouldKeepPlayerRowWithZeroCounters_WhenOnlyTeamEventsExist(bool isCustom)
    {
        // Arrange
        var scenario = await SeedTeamEventScenarioAsync(
            new ReportEventSeed(isCustom, IsPositive: true, Score: 1, IsLeadToGoal: true), includePersonalEvents: false);

        // Act
        var report = await _repository.GetTeamSummaryReportAsync(scenario.MatchId, scenario.TeamId, CancellationToken.None);

        // Assert
        var player = report.Should().ContainSingle(r => r.MatchLineupId == scenario.LineupId).Subject;
        player.Scores.Should().Be(0);
        player.TotalPositiveActions.Should().Be(0);
        player.TotalNegativeActions.Should().Be(0);
        player.PositiveGoalLeadingActions.Should().Be(0);
        player.NegativeGoalLeadingActions.Should().Be(0);
        player.PlayPercentage.Should().Be(50.0);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetPlayerDetailedReportAsync"/> returns only personal events when the
    /// player's lineup entry also carries a team event.
    /// </summary>
    /// <param name="isCustom">Whether the team event is a user-owned definition instead of a system one.</param>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GetPlayerDetailedReportAsync_ShouldExcludeTeamEvents(bool isCustom)
    {
        // Arrange
        var scenario = await SeedTeamEventScenarioAsync(
            new ReportEventSeed(isCustom, IsPositive: true, Score: 0, IsLeadToGoal: false), includePersonalEvents: true);

        // Act
        var report = await _repository.GetPlayerDetailedReportAsync(scenario.MatchId, scenario.LineupId, CancellationToken.None);

        // Assert
        report.Select(r => r.EventName).Should().Equal("Goal", "Bad Pass");
        report.Select(r => r.EventId).Should().NotContain(scenario.TeamEventId);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetPlayerDetailedReportAsync"/> returns a single player metadata row without
    /// event data when the player's only recorded event is a team event (an empty result would surface as HTTP 404).
    /// </summary>
    /// <param name="isCustom">Whether the team event is a user-owned definition instead of a system one.</param>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task GetPlayerDetailedReportAsync_ShouldReturnMetadataRow_WhenOnlyTeamEventsExist(bool isCustom)
    {
        // Arrange
        var scenario = await SeedTeamEventScenarioAsync(
            new ReportEventSeed(isCustom, IsPositive: true, Score: 0, IsLeadToGoal: false), includePersonalEvents: false);

        // Act
        var report = await _repository.GetPlayerDetailedReportAsync(scenario.MatchId, scenario.LineupId, CancellationToken.None);

        // Assert
        var row = report.Should().ContainSingle().Subject;
        row.MatchLineupId.Should().Be(scenario.LineupId);
        row.FirstName.Should().Be("F");
        row.LastName.Should().Be("L");
        row.EventId.Should().BeNull();
        row.EventName.Should().BeNull();
        row.IsPositive.Should().BeNull();
        row.EventTimestamp.Should().BeNull();
    }

    /// <summary>
    /// Verifies that <see cref="GameEventRepository.GetMatchEventsAsync"/> keeps team events on the match timeline
    /// next to personal events, although the player reports exclude them.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetMatchEventsAsync_ShouldKeepTeamEventsOnTimeline()
    {
        // Arrange
        var scenario = await SeedTeamEventScenarioAsync(
            new ReportEventSeed(IsCustom: false, IsPositive: true, Score: 0, IsLeadToGoal: false), includePersonalEvents: true);
        var gameEventRepository = new GameEventRepository(Fixture.ConnectionFactory);

        // Act
        var timeline = await gameEventRepository.GetMatchEventsAsync(scenario.MatchId, CancellationToken.None);

        // Assert
        timeline.Select(e => e.EventName).Should().Equal("Goal", "Bad Pass", "Timeout");
        timeline.Should().ContainSingle(e => e.Id == scenario.TeamEventId).Which.TeamId.Should().Be(scenario.TeamId);
    }

    private sealed record ReportEventSeed(bool IsCustom, bool IsPositive, int Score, bool IsLeadToGoal);

    private sealed record TeamEventScenario(Guid MatchId, Guid TeamId, Guid LineupId, Guid TeamEventId);

    /// <summary>
    /// Seeds a match with one home player on the field for half of a 10-minute period and one team event attributed to that
    /// player; optionally also a goal-leading <c>Goal</c> (score 1) and a goal-leading <c>Bad Pass</c> before the team event.
    /// </summary>
    /// <param name="teamEvent">The attributes of the team event.</param>
    /// <param name="includePersonalEvents">Whether the player's two personal events are recorded.</param>
    /// <returns>The identifiers of the seeded entities.</returns>
    private async Task<TeamEventScenario> SeedTeamEventScenarioAsync(ReportEventSeed teamEvent, bool includePersonalEvents)
    {
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var start = new DateTime(2026, 8, 8, 14, 0, 0, DateTimeKind.Utc);
        await InsertSummaryAnchorsAsync(conn, match.Id, context.HomeTeamId, 1,
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, start),
            (TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd, start.AddMinutes(10)));
        var lineupId = await SeedLineupWithPresenceAsync(
            conn, context.TournamentId, match.Id, context.HomeTeamId, start, start.AddMinutes(5));

        if (includePersonalEvents)
        {
            await InsertEventWithDefinitionAsync(conn, context.TournamentId, lineupId, start.AddMinutes(1), "Goal",
                new ReportEventSeed(IsCustom: false, IsPositive: true, Score: 1, IsLeadToGoal: true), isTeamEvent: false);
            await InsertEventWithDefinitionAsync(conn, context.TournamentId, lineupId, start.AddMinutes(2), "Bad Pass",
                new ReportEventSeed(IsCustom: false, IsPositive: false, Score: 0, IsLeadToGoal: true), isTeamEvent: false);
        }

        var teamEventId = await InsertEventWithDefinitionAsync(
            conn, context.TournamentId, lineupId, start.AddMinutes(3), "Timeout", teamEvent, isTeamEvent: true);

        return new TeamEventScenario(match.Id, context.HomeTeamId, lineupId, teamEventId);
    }

    /// <summary>
    /// Inserts an event definition for the tournament sport (owned by the tournament owner when custom) and one game event of it.
    /// </summary>
    /// <returns>The identifier of the created game event.</returns>
    private static async Task<Guid> InsertEventWithDefinitionAsync(
        DbConnection conn, Guid tournamentId, Guid lineupId, DateTime timestamp, string name, ReportEventSeed seed, bool isTeamEvent)
    {
        var definitionId = Guid.NewGuid();
        var eventId = Guid.NewGuid();

        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, score, isteamevent, createdat)
            SELECT @definitionId, sportid, CASE WHEN @IsCustom THEN ownerid END, @name, 'EVT', @IsPositive, @Score, @isTeamEvent, NOW()
            FROM public.tournaments WHERE id = @tournamentId;
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, isleadtogoal, createdat)
            VALUES (@eventId, @lineupId, @definitionId, 1, @timestamp, @IsLeadToGoal, NOW());",
            new
            {
                definitionId,
                eventId,
                tournamentId,
                lineupId,
                timestamp,
                name,
                isTeamEvent,
                seed.IsCustom,
                seed.IsPositive,
                seed.Score,
                seed.IsLeadToGoal
            });

        return eventId;
    }

    #endregion

    #region User Tracked Matches Tests

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CatchMatchAsync"/> successfully links a user to a match/team 
    /// context and returns true on the first call.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CatchMatchAsync_ShouldReturnTrue_WhenMatchIsCatchedFirstTime()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var userId = $"auth0|user-{Guid.NewGuid()}";
        await SeedUserAsync(userId, "catch1@test.com", "Catch User 1");

        // Act
        var result = await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);

        // Assert
        result.Should().BeTrue("catching a match for the first time should return true");

        var isCatched = await _repository.IsMatchCatchedByUserAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);
        isCatched.Should().BeTrue("tracking record should exist in the database");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CatchMatchAsync"/> returns false on duplicate invocations 
    /// due to idempotency enforcement (ON CONFLICT DO NOTHING).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CatchMatchAsync_ShouldReturnFalse_WhenMatchIsAlreadyCatchedByUser()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var userId = $"auth0|user-{Guid.NewGuid()}";
        await SeedUserAsync(userId, "catch2@test.com", "Catch User 2");

        await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);

        // Act
        var secondResult = await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);

        // Assert
        secondResult.Should().BeFalse("catching an already tracked match should return false");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.CatchMatchAsync"/> throws a database exception when the specified team 
    /// does not participate in the match (SQLSTATE P0001).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task CatchMatchAsync_ShouldThrowException_WhenTeamDoesNotParticipateInMatch()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var userId = $"auth0|user-{Guid.NewGuid()}";
        await SeedUserAsync(userId, "invalidteam@test.com", "Invalid Team User");

        var invalidTeamId = Guid.NewGuid();

        // Act
        Func<Task> act = async () => await _repository.CatchMatchAsync(match.Id, invalidTeamId, userId, CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<Npgsql.PostgresException>()
            .WithMessage("*does not participate in match*");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.IsMatchCatchedByUserAsync"/> returns false when no tracking record exists.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task IsMatchCatchedByUserAsync_ShouldReturnFalse_WhenTrackingRecordDoesNotExist()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var teamId = Guid.NewGuid();
        var userId = $"auth0|user-{Guid.NewGuid()}";

        // Act
        var result = await _repository.IsMatchCatchedByUserAsync(matchId, teamId, userId, CancellationToken.None);

        // Assert
        result.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.UncatchMatchAsync"/> removes the tracking link for User A, 
    /// but keeps the match in the database because User B is still tracking it.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UncatchMatchAsync_ShouldRemoveTrackingLinkAndKeepMatch_WhenOtherUserStillTracksIt()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var userA = $"auth0|userA-{Guid.NewGuid()}";
        var userB = $"auth0|userB-{Guid.NewGuid()}";

        await SeedUserAsync(userA, "usera@test.com", "User A");
        await SeedUserAsync(userB, "userb@test.com", "User B");

        await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userA, CancellationToken.None);
        await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userB, CancellationToken.None);

        // Act
        var isUncatched = await _repository.UncatchMatchAsync(match.Id, context.HomeTeamId, userA, CancellationToken.None);

        // Assert
        isUncatched.Should().BeTrue("uncatching an existing tracking link should return true");

        var isCatchedByA = await _repository.IsMatchCatchedByUserAsync(match.Id, context.HomeTeamId, userA, CancellationToken.None);
        isCatchedByA.Should().BeFalse("user A link must be removed");

        var isCatchedByB = await _repository.IsMatchCatchedByUserAsync(match.Id, context.HomeTeamId, userB, CancellationToken.None);
        isCatchedByB.Should().BeTrue("user B link must remain intact");

        var matchInDb = await _repository.GetByIdAsync(match.Id, CancellationToken.None);
        matchInDb.Should().NotBeNull("the match must remain in the database because User B still tracks it");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.UncatchMatchAsync"/> automatically deletes a quick match entity 
    /// from the database when the last tracking user uncatches it.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UncatchMatchAsync_ShouldRemoveTrackingLinkAndDeleteMatch_WhenLastUserUncatches()
    {
        // Arrange
        var matchId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var userId = $"auth0|single-user-{Guid.NewGuid():N}";

        await SeedUserAsync(userId, $"single_{Guid.NewGuid():N}@test.com", "Single Quick User");
        await SeedSportWithConfigAsync(sportId, $"QuickPolo_{Guid.NewGuid():N}", "QP", configId);
        await SeedQuickMatchSandboxAsync(sportId, configId);

        var match = await _repository.CreateQuickMatchAsync(matchId, sportId, userId, configId, isGuestTeam: false, CancellationToken.None);
        match.Should().NotBeNull();

        // Act
        var isUncatched = await _repository.UncatchMatchAsync(matchId, match!.HomeTeamId, userId, CancellationToken.None);

        // Assert
        isUncatched.Should().BeTrue();

        var isCatched = await _repository.IsMatchCatchedByUserAsync(matchId, match.HomeTeamId, userId, CancellationToken.None);
        isCatched.Should().BeFalse();

        var matchInDb = await _repository.GetByIdAsync(matchId, CancellationToken.None);
        matchInDb.Should().BeNull("quick match entity must be deleted automatically when no tracking records remain");
    }

    /// <summary>
    /// Verifies that UncatchMatchAsync removes the tracking link but DOES NOT delete the match entity
    /// when the match belongs to an ordinary tournament (not a JIT Quick Match).
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task UncatchMatchAsync_ShouldKeepOrdinaryMatch_WhenLastUserUncatches()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var userId = $"auth0|ordinary-uncatch-{Guid.NewGuid():N}";
        await SeedUserAsync(userId, $"ordinary_{Guid.NewGuid():N}@test.com", "Ordinary User");

        await _repository.CatchMatchAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);

        // Act
        var isUncatched = await _repository.UncatchMatchAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);

        // Assert
        isUncatched.Should().BeTrue("uncatching an existing tracking link should return true");

        var isCatched = await _repository.IsMatchCatchedByUserAsync(match.Id, context.HomeTeamId, userId, CancellationToken.None);
        isCatched.Should().BeFalse("tracking record must be removed");

        var matchInDb = await _repository.GetByIdAsync(match.Id, CancellationToken.None);
        matchInDb.Should().NotBeNull("an ordinary tournament match must NOT be deleted when untracked by the last user");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.GetCatchedMatchesByUserIdAsync"/> retrieves only matches 
    /// catched by the specified user, returning strongly-typed <see cref="MatchWithDetailsProjection"/> objects.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task GetCatchedMatchesByUserIdAsync_ShouldReturnOnlyCatchedMatchesForSpecifiedUser()
    {
        // Arrange
        var context1 = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context1.TournamentId, context1.HomeTeamId, context1.GuestTeamId, "CATCH-01");
        await _repository.UpsertMatchAsync(match1, CancellationToken.None);

        var context2 = await SeedMatchEnvironmentAsync();
        var match2 = CreateMatchModel(context2.TournamentId, context2.HomeTeamId, context2.GuestTeamId, "CATCH-02");
        await _repository.UpsertMatchAsync(match2, CancellationToken.None);

        var targetUserId = $"auth0|target-{Guid.NewGuid()}";
        var noiseUserId = $"auth0|noise-{Guid.NewGuid()}";

        await SeedUserAsync(targetUserId, "targetuser@test.com", "Target User");
        await SeedUserAsync(noiseUserId, "noiseuser@test.com", "Noise User");

        await _repository.CatchMatchAsync(match1.Id, context1.HomeTeamId, targetUserId, CancellationToken.None);
        await _repository.CatchMatchAsync(match2.Id, context2.HomeTeamId, noiseUserId, CancellationToken.None);

        // Act
        var catchedMatches = (await _repository.GetCatchedMatchesByUserIdAsync(targetUserId, CancellationToken.None)).ToList();

        // Assert
        catchedMatches.Should().HaveCount(1);

        var item = catchedMatches[0];
        item.Id.Should().Be(match1.Id);
        item.MatchNumber.Should().Be("CATCH-01");
        item.HomeTeamName.Should().NotBeNullOrEmpty();
        item.GuestTeamName.Should().NotBeNullOrEmpty();
        item.TournamentName.Should().NotBeNullOrEmpty();
    }

    #endregion

    #region SyncMatchBatchAsync Tests

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> atomically persists a batch of 
    /// game events (including spatial coordinates and shot coordinates when isshot = true), time anchors, and player presences, 
    /// returning confirmed synchronized entity IDs.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldPersistAllEntities_WhenDataIsValid()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        // 1. Seed MatchLineup for the Home Team
        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupId, mId = match.Id, rId = rosterData.id, posId = rosterData.positionid });

        // 2. Seed EventDefinition for the sport with isshot = true
        var sportId = await conn.ExecuteScalarAsync<Guid>(
            "SELECT sportid FROM public.tournaments WHERE id = @tId",
            new { tId = context.TournamentId });

        var eventDefId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, createdat) VALUES (@id, @sId, 'Goal', 'G', true, true, NOW())",
            new { id = eventDefId, sId = sportId });

        // 3. Prepare batch entities including general spatial coordinates and shot coordinates
        var eventEntity = new GameEvent
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupId,
            EventDefinitionId = eventDefId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            IsLeadToGoal = true,
            LocationX = 33.30m,
            LocationY = 66.60m,
            ShotLocationX = 12.50m,
            ShotLocationY = 45.80m,
            CreatedAt = DateTime.UtcNow
        };

        var anchorEntity = new TimeAnchor
        {
            Id = Guid.NewGuid(),
            MatchId = match.Id,
            TeamId = context.HomeTeamId,
            PeriodNumber = 1,
            Type = TTA.DataAccess.Enums.TimeAnchorType.PeriodStart,
            Timestamp = DateTime.UtcNow
        };

        var presenceEntity = new PlayerPresence
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupId,
            PeriodNumber = 1,
            TimeIn = DateTime.UtcNow,
            TimeOut = null
        };

        // Act
        var result = await _repository.SyncMatchBatchAsync(
            match.Id,
            [eventEntity],
            [anchorEntity],
            [presenceEntity],
            CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result.SyncedEventIds.Should().ContainSingle().Which.Should().Be(eventEntity.Id);
        result.SyncedAnchorIds.Should().ContainSingle().Which.Should().Be(anchorEntity.Id);
        result.SyncedPresenceIds.Should().ContainSingle().Which.Should().Be(presenceEntity.Id);

        // Verify direct database state persistence and spatial/shot coordinates matching
        var dbEventData = await conn.QueryFirstOrDefaultAsync<(bool Exists, decimal? LocationX, decimal? LocationY, decimal? ShotLocationX, decimal? ShotLocationY)>(
            @"SELECT 
                EXISTS(SELECT 1 FROM public.gameevents WHERE id = @id) AS Exists, 
                locationx AS LocationX, 
                locationy AS LocationY,
                shotlocationx AS ShotLocationX,
                shotlocationy AS ShotLocationY 
              FROM public.gameevents WHERE id = @id",
            new { id = eventEntity.Id });

        var dbAnchorExists = await conn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.timeanchors WHERE id = @id)", new { id = anchorEntity.Id });
        var dbPresenceExists = await conn.ExecuteScalarAsync<bool>(
            "SELECT EXISTS(SELECT 1 FROM public.playerpresences WHERE id = @id)", new { id = presenceEntity.Id });

        dbEventData.Exists.Should().BeTrue("synced game event record must exist in public.gameevents");
        dbEventData.LocationX.Should().Be(33.30m, "persisted LocationX must match the provided value");
        dbEventData.LocationY.Should().Be(66.60m, "persisted LocationY must match the provided value");
        dbEventData.ShotLocationX.Should().Be(12.50m, "persisted ShotLocationX must match provided value when isshot = true");
        dbEventData.ShotLocationY.Should().Be(45.80m, "persisted ShotLocationY must match provided value when isshot = true");

        dbAnchorExists.Should().BeTrue("synced time anchor record must exist in public.timeanchors");
        dbPresenceExists.Should().BeTrue("synced player presence record must exist in public.playerpresences");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> automatically masks shot coordinates
    /// (sets <c>shotlocationx</c> and <c>shotlocationy</c> to <c>null</c>) when the referenced event definition 
    /// has <c>isshot = false</c>, even if non-null shot coordinates were provided in the payload.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldMaskShotCoordinatesToNull_WhenEventDefinitionIsNotShot()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupId, mId = match.Id, rId = rosterData.id, posId = rosterData.positionid });

        var sportId = await conn.ExecuteScalarAsync<Guid>(
            "SELECT sportid FROM public.tournaments WHERE id = @tId",
            new { tId = context.TournamentId });

        // Seed EventDefinition for non-shot action (isshot = false)
        var eventDefId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, createdat) VALUES (@id, @sId, 'Exclusion', 'EX', false, false, NOW())",
            new { id = eventDefId, sId = sportId });

        // Prepare event with both general location and accidental shot location values
        var eventEntity = new GameEvent
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupId,
            EventDefinitionId = eventDefId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            IsLeadToGoal = false,
            LocationX = 15.00m,
            LocationY = 25.00m,
            ShotLocationX = 99.99m, // Accidental client payload for non-shot event
            ShotLocationY = 88.88m,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var result = await _repository.SyncMatchBatchAsync(
            match.Id,
            [eventEntity],
            [],
            [],
            CancellationToken.None);

        // Assert
        result.SyncedEventIds.Should().ContainSingle().Which.Should().Be(eventEntity.Id);

        var dbEvent = await conn.QueryFirstOrDefaultAsync<(decimal? LocationX, decimal? LocationY, decimal? ShotLocationX, decimal? ShotLocationY)>(
            "SELECT locationx AS LocationX, locationy AS LocationY, shotlocationx AS ShotLocationX, shotlocationy AS ShotLocationY FROM public.gameevents WHERE id = @id",
            new { id = eventEntity.Id });

        dbEvent.LocationX.Should().Be(15.00m, "general action location must be preserved");
        dbEvent.LocationY.Should().Be(25.00m, "general action location must be preserved");
        dbEvent.ShotLocationX.Should().BeNull("shotlocationx must be masked to NULL when isshot = false");
        dbEvent.ShotLocationY.Should().BeNull("shotlocationy must be masked to NULL when isshot = false");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> performs an upsert (DO UPDATE) 
    /// when syncing entities with existing primary key IDs, updating both general event attributes 
    /// and spatial shot coordinates.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldUpdateExistingEntities_OnConflict()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var rosterData = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context.TournamentId, teamId = context.HomeTeamId });

        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupId, mId = match.Id, rId = rosterData.id, posId = rosterData.positionid });

        var sportId = await conn.ExecuteScalarAsync<Guid>("SELECT sportid FROM public.tournaments WHERE id = @tId", new { tId = context.TournamentId });
        var eventDefId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, createdat) VALUES (@id, @sId, 'Goal', 'G', true, true, NOW())",
            new { id = eventDefId, sId = sportId });

        var eventId = Guid.NewGuid();
        var initialEvent = new GameEvent
        {
            Id = eventId,
            MatchLineupId = lineupId,
            EventDefinitionId = eventDefId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            IsLeadToGoal = false,
            ShotLocationX = 15.00m,
            ShotLocationY = 25.00m,
            CreatedAt = DateTime.UtcNow
        };

        await _repository.SyncMatchBatchAsync(match.Id, [initialEvent], [], [], CancellationToken.None);

        var updatedEvent = new GameEvent
        {
            Id = eventId,
            MatchLineupId = lineupId,
            EventDefinitionId = eventDefId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            IsLeadToGoal = true,
            ShotLocationX = 55.50m,
            ShotLocationY = 77.70m,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var result = await _repository.SyncMatchBatchAsync(match.Id, [updatedEvent], [], [], CancellationToken.None);

        // Assert
        result.SyncedEventIds.Should().ContainSingle().Which.Should().Be(eventId);

        var dbEvent = await conn.QueryFirstOrDefaultAsync<(bool IsLeadToGoal, decimal? ShotLocationX, decimal? ShotLocationY)>(
            "SELECT isleadtogoal AS IsLeadToGoal, shotlocationx AS ShotLocationX, shotlocationy AS ShotLocationY FROM public.gameevents WHERE id = @id",
            new { id = eventId });

        dbEvent.IsLeadToGoal.Should().BeTrue("existing event record must be updated upon batch re-sync");
        dbEvent.ShotLocationX.Should().Be(55.50m, "shotlocationx coordinate must be updated to the new value on conflict");
        dbEvent.ShotLocationY.Should().Be(77.70m, "shotlocationy coordinate must be updated to the new value on conflict");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises a PostgreSQL error (P0002) 
    /// when attempting to sync data for a non-existent match ID.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenMatchDoesNotExist()
    {
        // Arrange
        var nonExistentMatchId = Guid.NewGuid();

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(
            nonExistentMatchId,
            [],
            [],
            [],
            CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0002");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises a PostgreSQL error (P0001) 
    /// when the input array payload contains duplicate identifiers.
    /// </summary>
    /// <returns>A task representing the asynchronous test operation.</returns>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenPayloadContainsDuplicateIds()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var duplicateId = Guid.NewGuid();
        var event1 = new GameEvent
        {
            Id = duplicateId,
            MatchLineupId = Guid.NewGuid(),
            EventDefinitionId = Guid.NewGuid(),
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow
        };
        var event2 = new GameEvent
        {
            Id = duplicateId,
            MatchLineupId = Guid.NewGuid(),
            EventDefinitionId = Guid.NewGuid(),
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(
            match.Id,
            [event1, event2],
            [],
            [],
            CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises a PostgreSQL error (P0001)
    /// when a game event references a lineup belonging to a different match.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenLineupBelongsToDifferentMatch()
    {
        // Arrange
        var context1 = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context1.TournamentId, context1.HomeTeamId, context1.GuestTeamId, "M-01");
        await _repository.UpsertMatchAsync(match1, CancellationToken.None);

        var context2 = await SeedMatchEnvironmentAsync();
        var match2 = CreateMatchModel(context2.TournamentId, context2.HomeTeamId, context2.GuestTeamId, "M-02");
        await _repository.UpsertMatchAsync(match2, CancellationToken.None);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var rosterData2 = await conn.QueryFirstAsync<(Guid id, Guid positionid)>(
            "SELECT id, positionid FROM public.playerrosters WHERE tournamentid = @tId AND teamid = @teamId LIMIT 1",
            new { tId = context2.TournamentId, teamId = context2.HomeTeamId });

        var lineupIdMatch2 = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupIdMatch2, mId = match2.Id, rId = rosterData2.id, posId = rosterData2.positionid });

        var sportId = await conn.ExecuteScalarAsync<Guid>("SELECT sportid FROM public.tournaments WHERE id = @tId", new { tId = context1.TournamentId });
        var eventDefId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, createdat) VALUES (@id, @sId, 'Goal', 'G', true, NOW())",
            new { id = eventDefId, sId = sportId });

        var invalidEvent = new GameEvent
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupIdMatch2,
            EventDefinitionId = eventDefId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(
            match1.Id,
            [invalidEvent],
            [],
            [],
            CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises a PostgreSQL error (P0001)
    /// when a time anchor in the payload references a match ID different from p_match_id.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenAnchorRefersToDifferentMatch()
    {
        // Arrange
        var context1 = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context1.TournamentId, context1.HomeTeamId, context1.GuestTeamId);
        await _repository.UpsertMatchAsync(match1, CancellationToken.None);

        var match2Id = Guid.NewGuid();

        var invalidAnchor = new TimeAnchor
        {
            Id = Guid.NewGuid(),
            MatchId = match2Id,
            TeamId = context1.HomeTeamId,
            PeriodNumber = 1,
            Type = TTA.DataAccess.Enums.TimeAnchorType.PeriodStart,
            Timestamp = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(
            match1.Id,
            [],
            [invalidAnchor],
            [],
            CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises a PostgreSQL error (P0001)
    /// when attempting to update an entity ID that belongs to a different match (ID Hijacking protection).
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenAttemptingCrossMatchIdHijacking()
    {
        // Arrange
        var context1 = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context1.TournamentId, context1.HomeTeamId, context1.GuestTeamId);
        await _repository.UpsertMatchAsync(match1, CancellationToken.None);

        var context2 = await SeedMatchEnvironmentAsync();
        var match2 = CreateMatchModel(context2.TournamentId, context2.HomeTeamId, context2.GuestTeamId);
        await _repository.UpsertMatchAsync(match2, CancellationToken.None);

        var anchorIdInMatch2 = Guid.NewGuid();
        using (var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.OpenAsync();
            await conn.ExecuteAsync(@"
                INSERT INTO public.timeanchors (id, matchid, teamid, periodnumber, type, timestamp)
                VALUES (@id, @mId, @teamId, 1, 0, NOW())",
                new { id = anchorIdInMatch2, mId = match2.Id, teamId = context2.HomeTeamId });
        }

        var hijackingAnchor = new TimeAnchor
        {
            Id = anchorIdInMatch2,
            MatchId = match1.Id,
            TeamId = context1.HomeTeamId,
            PeriodNumber = 1,
            Type = TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd,
            Timestamp = DateTime.UtcNow
        };

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(
            match1.Id,
            [],
            [hijackingAnchor],
            [],
            CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> persists anchors for both participating teams
    /// with their own team perspective.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldPersistAnchorsForBothTeams()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var homeAnchor = CreateAnchor(match.Id, context.HomeTeamId, TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, DateTime.UtcNow.AddHours(-3));
        var guestAnchor = CreateAnchor(match.Id, context.GuestTeamId, TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, DateTime.UtcNow.AddHours(-1));

        // Act
        var result = await _repository.SyncMatchBatchAsync(match.Id, [], [homeAnchor, guestAnchor], [], CancellationToken.None);

        // Assert
        result.SyncedAnchorIds.Should().BeEquivalentTo([homeAnchor.Id, guestAnchor.Id]);

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        var persisted = (await conn.QueryAsync<(Guid Id, Guid TeamId)>(
            "SELECT id, teamid FROM public.timeanchors WHERE matchid = @mId", new { mId = match.Id })).ToList();

        persisted.Should().BeEquivalentTo([(homeAnchor.Id, context.HomeTeamId), (guestAnchor.Id, context.GuestTeamId)]);
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises P0001 when an anchor is scoped to a team
    /// that does not participate in the match.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenAnchorTeamDoesNotParticipateInMatch()
    {
        // Arrange
        var context1 = await SeedMatchEnvironmentAsync();
        var match1 = CreateMatchModel(context1.TournamentId, context1.HomeTeamId, context1.GuestTeamId);
        await _repository.UpsertMatchAsync(match1, CancellationToken.None);

        var context2 = await SeedMatchEnvironmentAsync();
        var foreignAnchor = CreateAnchor(match1.Id, context2.HomeTeamId, TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, DateTime.UtcNow);

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(match1.Id, [], [foreignAnchor], [], CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");
    }

    /// <summary>
    /// Verifies that <see cref="MatchRepository.SyncMatchBatchAsync"/> raises P0001 when an existing anchor identifier of one
    /// team is resubmitted for the other team of the same match (cross-team ID hijacking), leaving the original untouched.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatchAsync_ShouldThrowPostgresException_WhenAttemptingCrossTeamIdHijacking()
    {
        // Arrange
        var context = await SeedMatchEnvironmentAsync();
        var match = CreateMatchModel(context.TournamentId, context.HomeTeamId, context.GuestTeamId);
        await _repository.UpsertMatchAsync(match, CancellationToken.None);

        var homeAnchor = CreateAnchor(match.Id, context.HomeTeamId, TTA.DataAccess.Enums.TimeAnchorType.PeriodStart, DateTime.UtcNow.AddMinutes(-20));
        await _repository.SyncMatchBatchAsync(match.Id, [], [homeAnchor], [], CancellationToken.None);

        var hijackingAnchor = CreateAnchor(match.Id, context.GuestTeamId, TTA.DataAccess.Enums.TimeAnchorType.PeriodEnd, DateTime.UtcNow);
        hijackingAnchor.Id = homeAnchor.Id;

        // Act
        Func<Task> act = async () => await _repository.SyncMatchBatchAsync(match.Id, [], [hijackingAnchor], [], CancellationToken.None);

        // Assert
        var exception = await act.Should().ThrowAsync<Npgsql.PostgresException>();
        exception.Which.SqlState.Should().Be("P0001");

        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        var persisted = await conn.QuerySingleAsync<(Guid TeamId, int Type)>(
            "SELECT teamid, type FROM public.timeanchors WHERE id = @id", new { id = homeAnchor.Id });
        persisted.TeamId.Should().Be(context.HomeTeamId);
        persisted.Type.Should().Be((int)TTA.DataAccess.Enums.TimeAnchorType.PeriodStart);
    }

    #endregion

    #region Helpers

    private static TimeAnchor CreateAnchor(Guid matchId, Guid teamId, TTA.DataAccess.Enums.TimeAnchorType type, DateTime timestamp)
    {
        return new TimeAnchor
        {
            Id = Guid.NewGuid(),
            MatchId = matchId,
            TeamId = teamId,
            PeriodNumber = 1,
            Type = type,
            Timestamp = timestamp
        };
    }

    private sealed record RowCounts(long Teams, long Tournaments, long Rosters);

    /// <summary>
    /// Seeds the requesting user, a sport with one configuration and the Quick Match sandbox for that configuration.
    /// </summary>
    private async Task<(Guid SportId, Guid ConfigId, (Guid TournamentId, Guid HomeTeamId, Guid GuestTeamId, string OwnerId) Sandbox)> SeedQuickMatchContextAsync(string userId)
    {
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();

        await SeedUserAsync(userId, $"qm_{Guid.NewGuid():N}@example.com", "Quick Match User");
        await SeedSportWithConfigAsync(sportId, $"QuickPolo_{Guid.NewGuid():N}", "QPL", configId);
        var sandbox = await SeedQuickMatchSandboxAsync(sportId, configId);

        return (sportId, configId, sandbox);
    }

    private async Task SeedUserAsync(string userId, string email, string displayName)
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await conn.ExecuteAsync(@"
            INSERT INTO public.users (id, email, displayname, createdat) 
            VALUES (@id, @email, @displayName, NOW()) 
            ON CONFLICT (id) DO UPDATE SET 
                email = EXCLUDED.email, 
                displayname = EXCLUDED.displayname;",
            new { id = userId, email, displayName });
    }

    private async Task<(Guid TournamentId, Guid HomeTeamId, Guid GuestTeamId)> SeedMatchEnvironmentAsync()
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        var suffix = Guid.NewGuid().ToString()[..8];
        var shortCode = Guid.NewGuid().ToString()[..3].ToUpper();

        var userId = $"auth0|{Guid.NewGuid()}";
        await conn.ExecuteAsync("INSERT INTO public.users (id, email, displayname, createdat) VALUES (@id, @e, @n, NOW())",
            new { id = userId, e = $"owner_{suffix}@test.com", n = $"Owner {suffix}" }, transaction: transaction);

        var countryId = await conn.ExecuteScalarAsync<int>(
            "INSERT INTO public.countries (name, code, createdat) VALUES (@n, @c, NOW()) RETURNING id",
            new { n = $"Country_{suffix}", c = shortCode }, transaction: transaction);

        var regionId = await conn.ExecuteScalarAsync<int>(
            "INSERT INTO public.regions (countryid, name) VALUES (@c, @n) RETURNING id",
            new { c = countryId, n = $"Region_{suffix}" }, transaction: transaction);

        var cityId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.cities (id, regionid, name) VALUES (@id, @r, @n)",
            new { id = cityId, r = regionId, n = $"City_{suffix}" }, transaction: transaction);

        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var shortName = $"S_{sportId:N}"[..10];

        await conn.ExecuteAsync(@"
            INSERT INTO public.sports (id, name, shortname, defaultconfigid) 
            VALUES (@id, @n, @sn, @cfg)",
            new { id = sportId, n = $"Sport_{suffix}", sn = shortName, cfg = configId }, transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth) 
            VALUES (@id, @s, false, 2, 45, 'Large', 20, 11, 7, 'Playground', 25, 20)",
            new { id = configId, s = sportId }, transaction: transaction);

        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, startdate, createdat) 
            VALUES (@id, @s, @cfg, @ct, @o, @n, NOW(), NOW())",
            new { id = tournamentId, s = sportId, cfg = configId, ct = cityId, o = userId, n = $"Tourney_{suffix}" }, transaction: transaction);

        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@id, @c, @n, NOW())",
            new { id = clubId, c = cityId, n = $"Club_{suffix}" }, transaction: transaction);

        var homeTeamId = await SeedTeamAndRosterAsync(conn, transaction, clubId, sportId, tournamentId, $"Home_{suffix}");
        var guestTeamId = await SeedTeamAndRosterAsync(conn, transaction, clubId, sportId, tournamentId, $"Guest_{suffix}");

        await transaction.CommitAsync();

        return (tournamentId, homeTeamId, guestTeamId);
    }

    private static async Task<Guid> SeedTeamAndRosterAsync(
        System.Data.IDbConnection conn,
        System.Data.IDbTransaction transaction,
        Guid clubId,
        Guid sportId,
        Guid tournamentId,
        string name)
    {
        var teamId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @c, @s, @n, 0, NOW())",
            new { id = teamId, c = clubId, s = sportId, n = name }, transaction: transaction);

        var playerId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat) VALUES (@id, @c, 'F', 'L', '2000-01-01', 0, NOW())",
            new { id = playerId, c = clubId }, transaction: transaction);

        var posId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.playerpositiondefinitions (id, sportid, name, shortname) VALUES (@id, @s, 'Forward', 'FW')",
            new { id = posId, s = sportId }, transaction: transaction);

        await conn.ExecuteAsync("SELECT public.upsert_player_to_roster(@id, @tid, @teamid, @pid, @posid, 10, NOW())",
            new { id = Guid.NewGuid(), tid = tournamentId, teamid = teamId, pid = playerId, posid = posId }, transaction: transaction);

        return teamId;
    }

    private static Match CreateMatchModel(Guid tournamentId, Guid homeId, Guid guestId, string matchNumber = "M-TEST")
    {
        return new Match
        {
            Id = Guid.NewGuid(),
            TournamentId = tournamentId,
            HomeTeamId = homeId,
            GuestTeamId = guestId,
            MatchNumber = matchNumber,
            ScheduledAt = DateTime.UtcNow.AddHours(2),
            Venue = "Main Arena",
            CreatedAt = DateTime.UtcNow
        };
    }

    #endregion
}