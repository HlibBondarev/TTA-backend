using Dapper;
using FluentAssertions;
using TTA.DataAccess.Enums;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests verifying the Waterpolo system event definition catalog (26 definitions, their
/// <c>defaultposition</c> ordering and disciplinary attributes <c>maxpersonalfouls</c>, <c>foulimpact</c>
/// and <c>penaltydurationseconds</c>) produced by <c>03-Infrastructure-and-Seed.sql</c>.
/// </summary>
public class WaterpoloSeedDataTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");

    private static readonly string[] ExpectedPositiveShortNamesInOrder =
        ["G", "SOG", "ST", "A", "EE", "SP", "ASV", "FB", "SW", "PE"];

    private static readonly string[] ExpectedNegativeShortNamesInOrder =
        ["GC", "MS", "TO", "E", "BP", "PB", "OF", "SB", "GKE", "BU", "SL", "PC", "RC18", "RC4M", "RCP", "OG"];

    private static readonly string[] RemovedShortNames = ["DA", "FT", "CAS", "PEO", "PED", "STO", "STD", "CAC"];

    private sealed record SeededDefinition(
        string Name, string ShortName, bool IsPositive, int FoulImpact, int? PenaltyDurationSeconds, int? DefaultPosition);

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
    [InlineData("Red Card (18s)", "RC18", FoulImpact.DisqualificationWithSub, 18)]
    [InlineData("Red Card (4 Min)", "RC4M", FoulImpact.DisqualificationWithSub, 240)]
    [InlineData("Red Card (Penalty)", "RCP", FoulImpact.DisqualificationWithSub, null)]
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
    /// Verifies that only the five disciplinary events carry a non-default foul impact and that every other
    /// Waterpolo event (positive actions, Exclusion Earned, Penalty Earned, Offensive Foul, Ball Under, etc.)
    /// is seeded with <c>FoulImpact.None</c> and no penalty duration, with expected polarity for every definition.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldAssignNoneAndNullDuration_ToAllOtherWaterpoloEvents()
    {
        // Arrange
        await ReapplySeedAsync();
        var disciplinaryShortNames = new[] { "E", "PC", "RC18", "RC4M", "RCP" };

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();
        var others = definitions.Where(d => !disciplinaryShortNames.Contains(d.ShortName) || d.IsPositive).ToList();

        // Assert
        definitions.Should().HaveCount(26);
        others.Should().HaveCount(21);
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
    /// <c>STO</c>, <c>STD</c>, <c>CAC</c>) are no longer seeded.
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
    /// Verifies that the legacy single "Red Card" definition has been replaced by three distinct red card definitions.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldContainThreeRedCardDefinitions_AndNoLegacyRedCard()
    {
        // Arrange
        await ReapplySeedAsync();

        // Act
        var definitions = await GetWaterpoloDefinitionsAsync();

        // Assert
        definitions.Should().NotContain(d => d.Name == "Red Card");
        definitions.Where(d => d.Name.StartsWith("Red Card")).Should().HaveCount(3);
    }

    private async Task<List<SeededDefinition>> GetWaterpoloDefinitionsAsync()
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var rows = await conn.QueryAsync<SeededDefinition>(@"
            SELECT name AS Name, shortname AS ShortName, ispositive AS IsPositive,
                   foulimpact AS FoulImpact, penaltydurationseconds AS PenaltyDurationSeconds,
                   defaultposition AS DefaultPosition
            FROM public.eventdefinitions
            WHERE sportid = @sportId AND ownerid IS NULL AND issoftdeleted = FALSE",
            new { sportId = WaterpoloSportId });

        return rows.ToList();
    }

    /// <summary>
    /// Resets the database (removing any seed already applied by the shared fixture) and re-applies the seed script.
    /// </summary>
    private async Task ReapplySeedAsync()
    {
        await Fixture.ResetDatabaseAsync();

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