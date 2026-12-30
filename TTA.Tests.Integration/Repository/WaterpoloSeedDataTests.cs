using Dapper;
using FluentAssertions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests verifying the Waterpolo system event definition catalog (26 definitions, their
/// <c>defaultposition</c> ordering, the <c>isteamevent</c> flag and disciplinary attributes <c>maxpersonalfouls</c>,
/// <c>foulimpact</c> and <c>penaltydurationseconds</c>) produced by <c>03-Infrastructure-and-Seed.sql</c>,
/// including the in-place upgrade of databases seeded with the legacy split red card definitions.
/// </summary>
public class WaterpoloSeedDataTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");
    private static readonly Guid SaveId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f55");
    private static readonly Guid RedCardId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f80");
    private static readonly Guid OwnGoalId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f82");
    private static readonly Guid LegacyRedCard18SecondsId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f83");
    private static readonly Guid LegacyRedCardPenaltyId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f84");
    private static readonly Guid TimeoutId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f85");
    private static readonly Guid PenaltyMissedId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f86");

    private static readonly string[] ExpectedPositiveShortNamesInOrder =
        ["G", "SOG", "ST", "A", "EE", "SP", "ASV", "FB", "SW", "PE", "TA"];

    private static readonly string[] ExpectedNegativeShortNamesInOrder =
        ["GC", "MS", "TO", "E", "BP", "PB", "OF", "SB", "GKE", "BU", "SL", "PC", "RC", "OG", "PM"];

    private static readonly string[] RemovedShortNames =
        ["DA", "FT", "CAS", "PEO", "PED", "STO", "STD", "CAC", "RC18", "RC4M", "RCP"];

    private sealed record SeededDefinition(
        Guid Id,
        string Name,
        string ShortName,
        bool IsPositive,
        bool IsShot,
        int Score,
        int FoulImpact,
        int? PenaltyDurationSeconds,
        int? DefaultPosition,
        bool IsTeamEvent,
        bool IsSoftDeleted);

    /// <summary>
    /// Verifies that both Waterpolo configurations are seeded with <c>maxpersonalfouls = 3</c>.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldSetMaxPersonalFoulsToThree_ForBothWaterpoloConfigurations()
    {
        // Arrange
        await ReapplySeedAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var limits = (await conn.QueryAsync<int?>(
            "SELECT maxpersonalfouls FROM public.sportconfigurations WHERE sportid = @sportId",
            new { sportId = WaterpoloSportId })).ToList();

        // Assert
        limits.Should().HaveCount(2);
        limits.Should().OnlyContain(l => l == 3);
    }

    /// <summary>
    /// Verifies the exact foul impact and penalty duration mapping of the disciplinary Waterpolo event definitions.
    /// </summary>
    [Theory]
    [InlineData("Exclusion", "E", FoulImpact.PersonalFoul, 18)]
    [InlineData("Penalty Committed", "PC", FoulImpact.PersonalFoul, null)]
    [InlineData("Red Card", "RC", FoulImpact.DisqualificationWithSub, null)]
    public async Task Seed_ShouldAssignDisciplinaryAttributes_ToWaterpoloFoulEvents(
        string name, string shortName, FoulImpact expectedImpact, int? expectedDuration)
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definition = await GetWaterpoloDefinitionsAsync();
        var row = definition.Single(d => d.Name == name && d.ShortName == shortName && !d.IsPositive);

        // Assert
        row.FoulImpact.Should().Be((int)expectedImpact);
        row.PenaltyDurationSeconds.Should().Be(expectedDuration);
    }

    /// <summary>
    /// Verifies that only the three disciplinary events carry a non-default foul impact and that every other
    /// Waterpolo event (positive actions, Timeout, Exclusion Earned, Penalty Earned, Offensive Foul, Ball Under, etc.)
    /// is seeded with <c>FoulImpact.None</c> and no penalty duration, with expected polarity for every definition.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldAssignNoneAndNullDuration_ToAllOtherWaterpoloEvents()
    {
        // Arrange
        await ReapplySeedAsync();
        var disciplinaryShortNames = new[] { "E", "PC", "RC" };

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();
        var others = definitions.Where(d => !disciplinaryShortNames.Contains(d.ShortName) || d.IsPositive).ToList();

        // Assert
        definitions.Should().HaveCount(26);
        others.Should().HaveCount(23);
        others.Should().OnlyContain(d => d.FoulImpact == (int)FoulImpact.None && d.PenaltyDurationSeconds == null);

        definitions.Where(d => d.IsPositive)
            .Select(d => d.ShortName)
            .Should().BeEquivalentTo(ExpectedPositiveShortNamesInOrder);

        definitions.Where(d => !d.IsPositive)
            .Select(d => d.ShortName)
            .Should().BeEquivalentTo(ExpectedNegativeShortNamesInOrder);
    }

    /// <summary>
    /// Verifies that the eight pruned Waterpolo definitions (<c>DA</c>, <c>FT</c>, <c>CAS</c>, <c>PEO</c>, <c>PED</c>,
    /// <c>STO</c>, <c>STD</c>, <c>CAC</c>) and the three split red cards (<c>RC18</c>, <c>RC4M</c>, <c>RCP</c>) are not seeded.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldNotContainPrunedDefinitions()
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();

        // Assert
        definitions.Select(d => d.ShortName).Should().NotIntersectWith(RemovedShortNames);
    }

    /// <summary>
    /// Verifies that positive and negative Waterpolo definitions are numbered contiguously from 1 by
    /// <c>defaultposition</c> in the expected display order.
    /// </summary>
    /// <param name="isPositive">The polarity of the definitions under test.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task Seed_ShouldOrderWaterpoloDefinitionsByDefaultPosition(bool isPositive)
    {
        // Arrange
        await ReapplySeedAsync();
        var expectedOrder = isPositive ? ExpectedPositiveShortNamesInOrder : ExpectedNegativeShortNamesInOrder;

        // Act
        var ordered = (await GetWaterpoloDefinitionsAsync())
            .Where(d => d.IsPositive == isPositive)
            .OrderBy(d => d.DefaultPosition)
            .ToList();

        // Assert
        ordered.Select(d => d.ShortName).Should().Equal(expectedOrder);
        ordered.Select(d => d.DefaultPosition).Should().Equal(Enumerable.Range(1, expectedOrder.Length).Select(i => (int?)i));
    }

    /// <summary>
    /// Verifies that the consolidated <c>Red Card</c> (<c>RC</c>) is the only active red card definition and that it
    /// reuses the original red card identifier.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldContainSingleRedCardDefinition()
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();

        // Assert
        var redCard = definitions.Should().ContainSingle(d => d.Name.StartsWith("Red Card")).Subject;
        redCard.Should().Be(ExpectedRedCard);
    }

    /// <summary>
    /// Verifies that <c>Timeout</c> (<c>TA</c>) is the only Waterpolo system definition flagged as a team event.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldFlagOnlyTimeoutAsTeamEvent()
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();

        // Assert
        definitions.Should().ContainSingle(d => d.IsTeamEvent).Which.Should().Be(ExpectedTimeout);
        definitions.Where(d => !d.IsTeamEvent).Should().HaveCount(25);
    }

    /// <summary>
    /// Verifies that <c>Penalty Missed</c> (<c>PM</c>) is seeded as a negative, unscored shot without a personal foul,
    /// at the last negative position.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldContainPenaltyMissedAsUnscoredShot()
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();

        // Assert
        definitions.Should().ContainSingle(d => d.Id == PenaltyMissedId).Which.Should().Be(ExpectedPenaltyMissed);
    }

    /// <summary>
    /// Verifies that re-running the seed on a database holding the legacy split red cards upgrades the catalog in place:
    /// <c>RC4M</c> becomes the single <c>Red Card</c>, <c>RC18</c> and <c>RCP</c> are only soft-deleted (a historical
    /// game event keeps referencing <c>RC18</c>), <c>Own Goal</c> is renumbered,
    /// <c>Timeout</c> and <c>Penalty Missed</c> are inserted.
    /// The seed is applied twice to prove that the upgrade is idempotent.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldUpgradeLegacyRedCardsInPlace_WhenDatabaseHoldsHistoricalEvents()
    {
        // Arrange
        await ReapplySeedAsync();
        await RestoreLegacyRedCardCatalogAsync();
        var (matchId, eventId) = await SeedHistoricalEventAsync(LegacyRedCard18SecondsId);

        // Act
        await ApplySeedAsync();
        await ApplySeedAsync();

        // Assert
        var all = (await GetWaterpoloDefinitionsAsync(includeSoftDeleted: true)).ToDictionary(d => d.Id);
        all.Values.Count(d => !d.IsSoftDeleted).Should().Be(26);
        all[RedCardId].Should().Be(ExpectedRedCard);
        all[TimeoutId].Should().Be(ExpectedTimeout);
        all[PenaltyMissedId].Should().Be(ExpectedPenaltyMissed);
        all[OwnGoalId].DefaultPosition.Should().Be(14);
        all[LegacyRedCard18SecondsId].IsSoftDeleted.Should().BeTrue();
        all[LegacyRedCardPenaltyId].IsSoftDeleted.Should().BeTrue();

        var timeline = await new GameEventRepository(Fixture.ConnectionFactory).GetMatchEventsAsync(matchId);
        var historicalEvent = timeline.Should().ContainSingle().Subject;
        historicalEvent.Id.Should().Be(eventId);
        historicalEvent.EventDefinitionId.Should().Be(LegacyRedCard18SecondsId);
        historicalEvent.EventName.Should().Be("Red Card (18s)");
    }

    /// <summary>
    /// Verifies that re-running the seed turns the legacy <c>Save</c> (<c>ASV</c>, <c>isshot = false</c>) into a shot
    /// definition in place. The seed is applied twice to prove that the upgrade is idempotent.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldFlagSaveAsShot_WhenDatabaseHoldsLegacyDefinition()
    {
        // Arrange
        await ReapplySeedAsync();
        await RestoreLegacySaveAsync();

        // Act
        await ApplySeedAsync();
        await ApplySeedAsync();

        // Assert
        var definitions = await GetWaterpoloDefinitionsAsync();
        definitions.Should().HaveCount(26);
        definitions.Should().ContainSingle(d => d.ShortName == "ASV").Which.Should().Be(ExpectedSave);
    }

    /// <summary>
    /// Verifies that <c>public.sync_match_batch</c> keeps the shot map coordinates of a <c>Save</c> recorded with the
    /// seeded system definition.
    /// </summary>
    [Fact]
    public async Task SyncMatchBatch_ShouldRetainShotCoordinates_ForSeededSaveEvents()
    {
        // Arrange
        await ReapplySeedAsync();
        var (matchId, lineupId) = await SeedMatchWithLineupAsync();
        var save = new GameEvent
        {
            Id = Guid.NewGuid(),
            MatchLineupId = lineupId,
            EventDefinitionId = SaveId,
            PeriodNumber = 1,
            EventTimestamp = DateTime.UtcNow,
            LocationX = 4.00m,
            LocationY = 50.00m,
            ShotLocationX = 62.20m,
            ShotLocationY = 18.18m,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        await new MatchRepository(Fixture.ConnectionFactory)
            .SyncMatchBatchAsync(matchId, [save], [], [], CancellationToken.None);

        // Assert
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var stored = await conn.QuerySingleAsync<(decimal? ShotLocationX, decimal? ShotLocationY)>(
            "SELECT shotlocationx, shotlocationy FROM public.gameevents WHERE id = @id", new { id = save.Id });
        stored.ShotLocationX.Should().Be(62.20m);
        stored.ShotLocationY.Should().Be(18.18m);
    }

    private static SeededDefinition ExpectedSave => new(
        SaveId, "Save", "ASV", IsPositive: true, IsShot: true, Score: 0, (int)FoulImpact.None,
        PenaltyDurationSeconds: null, DefaultPosition: 7, IsTeamEvent: false, IsSoftDeleted: false);

    private static SeededDefinition ExpectedRedCard => new(
        RedCardId, "Red Card", "RC", IsPositive: false, IsShot: false, Score: 0, (int)FoulImpact.DisqualificationWithSub,
        PenaltyDurationSeconds: null, DefaultPosition: 13, IsTeamEvent: false, IsSoftDeleted: false);

    private static SeededDefinition ExpectedTimeout => new(
        TimeoutId, "Timeout", "TA", IsPositive: true, IsShot: false, Score: 0, (int)FoulImpact.None,
        PenaltyDurationSeconds: null, DefaultPosition: 11, IsTeamEvent: true, IsSoftDeleted: false);

    private static SeededDefinition ExpectedPenaltyMissed => new(
        PenaltyMissedId, "Penalty Missed", "PM", IsPositive: false, IsShot: true, Score: 0, (int)FoulImpact.None,
        PenaltyDurationSeconds: null, DefaultPosition: 15, IsTeamEvent: false, IsSoftDeleted: false);

    /// <summary>
    /// Rewrites the seeded catalog to its legacy state: three split red cards, <c>Own Goal</c> at position 16,
    /// no <c>Timeout</c> and no <c>Penalty Missed</c>.
    /// </summary>
    private async Task RestoreLegacyRedCardCatalogAsync()
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            DELETE FROM public.eventdefinitions WHERE id IN (@TimeoutId, @PenaltyMissedId);
            UPDATE public.eventdefinitions
            SET name = 'Red Card (4 Min)', shortname = 'RC4M', penaltydurationseconds = 240, defaultposition = 14
            WHERE id = @RedCardId;
            UPDATE public.eventdefinitions SET defaultposition = 16 WHERE id = @OwnGoalId;
            INSERT INTO public.eventdefinitions
                (id, sportid, ownerid, name, shortname, ispositive, defaultposition, foulimpact, penaltydurationseconds, createdat)
            VALUES
                (@LegacyRedCard18SecondsId, @WaterpoloSportId, NULL, 'Red Card (18s)', 'RC18', false, 13, 2, 18, NOW()),
                (@LegacyRedCardPenaltyId, @WaterpoloSportId, NULL, 'Red Card (Penalty)', 'RCP', false, 15, 2, NULL, NOW());",
            new { TimeoutId, PenaltyMissedId, RedCardId, OwnGoalId, LegacyRedCard18SecondsId, LegacyRedCardPenaltyId, WaterpoloSportId });
    }

    /// <summary>
    /// Rewrites the seeded <c>Save</c> to its legacy state, in which it was not a shot.
    /// </summary>
    private async Task RestoreLegacySaveAsync()
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(
            "UPDATE public.eventdefinitions SET isshot = false WHERE id = @SaveId", new { SaveId });
    }

    /// <summary>
    /// Records a game event of the given definition in a new match of the seeded Quick Match sandbox.
    /// </summary>
    /// <param name="eventDefinitionId">The event definition referenced by the game event.</param>
    /// <returns>The identifiers of the created match and game event.</returns>
    private async Task<(Guid MatchId, Guid EventId)> SeedHistoricalEventAsync(Guid eventDefinitionId)
    {
        var (matchId, lineupId) = await SeedMatchWithLineupAsync();
        var eventId = Guid.NewGuid();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, createdat)
            VALUES (@eventId, @lineupId, @eventDefinitionId, 1, NOW(), NOW());",
            new { eventId, lineupId, eventDefinitionId });

        return (matchId, eventId);
    }

    /// <summary>
    /// Creates a match of the seeded Quick Match sandbox with one player of the home team in its lineup.
    /// </summary>
    /// <returns>The identifiers of the created match and lineup entry.</returns>
    private async Task<(Guid MatchId, Guid LineupId)> SeedMatchWithLineupAsync()
    {
        var matchId = Guid.NewGuid();
        var lineupId = Guid.NewGuid();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, createdat)
            VALUES (@matchId, @tournamentId, @homeTeamId, @guestTeamId, NOW(), NOW());
            INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid)
            SELECT @lineupId, @matchId, id, number, positionid FROM public.playerrosters WHERE id = @rosterId;",
            new
            {
                matchId,
                lineupId,
                tournamentId = Guid.Parse("33333333-3333-3333-3333-000000000070"),
                homeTeamId = Guid.Parse("22222222-2222-2222-1111-000000000001"),
                guestTeamId = Guid.Parse("22222222-2222-2222-2222-000000000001"),
                rosterId = Guid.Parse("55555555-5555-5555-7011-000000000002")
            });

        return (matchId, lineupId);
    }

    private async Task<List<SeededDefinition>> GetWaterpoloDefinitionsAsync(bool includeSoftDeleted = false)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var rows = await conn.QueryAsync<SeededDefinition>(@"
            SELECT id AS Id, name AS Name, shortname AS ShortName, ispositive AS IsPositive,
                   isshot AS IsShot, score AS Score,
                   foulimpact AS FoulImpact, penaltydurationseconds AS PenaltyDurationSeconds,
                   defaultposition AS DefaultPosition, isteamevent AS IsTeamEvent, issoftdeleted AS IsSoftDeleted
            FROM public.eventdefinitions
            WHERE sportid = @sportId AND ownerid IS NULL AND (@includeSoftDeleted OR issoftdeleted = FALSE)",
            new { sportId = WaterpoloSportId, includeSoftDeleted });

        return rows.ToList();
    }

    /// <summary>
    /// Resets the database (removing any seed already applied by the shared fixture) and re-applies the seed script.
    /// </summary>
    private async Task ReapplySeedAsync()
    {
        await Fixture.ResetDatabaseAsync();
        await ApplySeedAsync();
    }

    /// <summary>
    /// Applies the seed script on top of the current database state.
    /// </summary>
    private async Task ApplySeedAsync()
    {
        var seedPath = FindSeedScript();
        var sql = await File.ReadAllTextAsync(seedPath);

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(sql);
    }

    private static string FindSeedScript()
    {
        var current = new DirectoryInfo(AppContext.BaseDirectory);

        while (current != null)
        {
            var candidate = Path.Combine(current.FullName, "TTA.DataAccess", "SQLScripts", "03-Infrastructure-and-Seed.sql");
            if (File.Exists(candidate))
            {
                return candidate;
            }

            current = current.Parent;
        }

        throw new FileNotFoundException("Could not locate 03-Infrastructure-and-Seed.sql walking up from the test output directory.");
    }
}