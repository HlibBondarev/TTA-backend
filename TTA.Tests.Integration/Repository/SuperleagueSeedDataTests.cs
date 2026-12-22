using Dapper;
using FluentAssertions;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests verifying the Ukrainian Men's Water Polo Championship (Super League), 2026/2027 Season,
/// Round 2, Group B seed produced by <c>04-Superleague-26-27-R2-GB.sql</c> on top of
/// <c>03-Infrastructure-and-Seed.sql</c>, including its consumption by the match analysis snapshot functions.
/// </summary>
public class SuperleagueSeedDataTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private const string BaseSeedFileName = "03-Infrastructure-and-Seed.sql";
    private const string SuperleagueSeedFileName = "04-Superleague-26-27-R2-GB.sql";
    private const string OwnerEmail = "hlib.bondarev@gmail.com";
    private const string TournamentName = "Ukrainian Men's Championship (Super League). 2026/2027 Season (Round 2, Group B)";
    private const string StandardFieldSize = "25x20 sq.m.";
    private const string GoalkeeperShortName = "GK";
    private const string UtilityShortName = "UTL";
    private const int RosterSize = 15;
    private const int GroupBTeamCount = 3;
    private const int MatchCount = 3;
    private const int SystemEventDefinitionCount = 26;

    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");
    private static readonly Guid StandardConfigId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f70");
    private static readonly Guid TournamentId = Guid.Parse("33333333-3333-3333-0238-000000000001");
    private static readonly Guid FirstMatchId = Guid.Parse("66666666-6666-6666-0238-000000000001");
    private static readonly Guid MariupolTeamId = Guid.Parse("22222222-2222-2222-0238-000000000001");
    private static readonly Guid KharkivOblastTeamId = Guid.Parse("22222222-2222-2222-0238-000000000005");

    private static readonly string[] ExpectedClubNames =
    [
        "SHVSM VC \"Mariupol\"",
        "VC \"Dynamo\" Lviv",
        "VC \"Aquatico\" Lviv",
        "\"KIVS-Levy\" (Lviv)",
        "Kharkiv Oblast Team",
        "VC \"Kharkiv\" (NTU \"KhPI\" - SHVSM)"
    ];

    private const string SeedCountsSql = @"
        SELECT
            (SELECT COUNT(*) FROM public.countries) AS Countries,
            (SELECT COUNT(*) FROM public.regions) AS Regions,
            (SELECT COUNT(*) FROM public.cities) AS Cities,
            (SELECT COUNT(*) FROM public.clubs) AS Clubs,
            (SELECT COUNT(*) FROM public.teams) AS Teams,
            (SELECT COUNT(*) FROM public.tournaments) AS Tournaments,
            (SELECT COUNT(*) FROM public.players) AS Players,
            (SELECT COUNT(*) FROM public.playerrosters) AS PlayerRosters,
            (SELECT COUNT(*) FROM public.matches) AS Matches,
            (SELECT COUNT(*) FROM public.matchlineups) AS MatchLineups,
            (SELECT COUNT(*) FROM public.usertrackedmatches) AS UserTrackedMatches,
            (SELECT COUNT(*) FROM auth.accesspolicies) AS AccessPolicies,
            (SELECT id FROM public.countries WHERE code = 'UA') AS UkraineId";

    private sealed record SeedCounts(
        long Countries,
        long Regions,
        long Cities,
        long Clubs,
        long Teams,
        long Tournaments,
        long Players,
        long PlayerRosters,
        long Matches,
        long MatchLineups,
        long UserTrackedMatches,
        long AccessPolicies,
        int UkraineId);

    private sealed record SeededTeam(string Name, string ClubName, Guid SportId, int? MinBirthYear, int Gender);

    private sealed record SeededTournament(
        Guid SportId,
        Guid ConfigurationId,
        string CityName,
        string OwnerEmail,
        bool IsJit,
        DateTime StartDate,
        DateTime? EndDate);

    private sealed record SeededRosterRow(int Number, string PositionShortName, Guid PlayerClubId, Guid TeamClubId, int PlayerGender);

    private sealed record AnalysisContextRow(Guid TournamentId, string TournamentName, Guid SportId, Guid ConfigurationId, string FieldSize);

    /// <summary>
    /// Verifies that re-running <c>04-Superleague-26-27-R2-GB.sql</c> after <c>03</c> + <c>04</c> neither duplicates
    /// rows nor changes the resolved <c>SERIAL</c> identifiers, and never inserts access policies.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldBeIdempotent_WhenSuperleagueSeedAppliedTwice()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var before = await conn.QuerySingleAsync<SeedCounts>(SeedCountsSql);

        // Act
        await conn.ExecuteAsync(await ReadSeedScriptAsync(SuperleagueSeedFileName));

        // Assert
        var after = await conn.QuerySingleAsync<SeedCounts>(SeedCountsSql);
        after.Should().Be(before);
        after.AccessPolicies.Should().Be(1, "only the Global FullControl policy from 03 must exist");
    }

    /// <summary>
    /// Verifies that the Ukrainian geography (1 country, 4 oblasts, 4 cities) is seeded and each city
    /// belongs to its expected oblast.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldCreateUkrainianGeography()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var cities = (await conn.QueryAsync<(string City, string Region)>(@"
            SELECT ci.name, r.name
            FROM public.cities ci
            JOIN public.regions r ON r.id = ci.regionid
            JOIN public.countries co ON co.id = r.countryid
            WHERE co.code = 'UA' AND co.name = 'Ukraine'")).ToList();

        // Assert
        cities.Should().BeEquivalentTo(
        [
            ("Mariupol", "Donetsk Oblast"),
            ("Lviv", "Lviv Oblast"),
            ("Kharkiv", "Kharkiv Oblast"),
            ("Kamianske", "Dnipropetrovsk Oblast")
        ]);
    }

    /// <summary>
    /// Verifies that when <c>Ukraine</c> already exists under a 3-letter ISO code (<c>UKR</c>), applying
    /// <c>04-Superleague-26-27-R2-GB.sql</c> preserves the pre-existing country ID, attaches all four oblasts to it,
    /// and remains idempotent on re-execution.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldPreservePreExistingUkraineCountryId_WhenCountryExistsWithThreeLetterCode()
    {
        // Arrange
        await Fixture.ResetDatabaseAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(await ReadSeedScriptAsync(BaseSeedFileName));
        var preExistingId = await conn.ExecuteScalarAsync<int>(
            "INSERT INTO public.countries (name, code) VALUES ('Ukraine', 'UKR') RETURNING id");
        var superleagueSql = await ReadSeedScriptAsync(SuperleagueSeedFileName);

        // Act
        await conn.ExecuteAsync(superleagueSql);
        await conn.ExecuteAsync(superleagueSql);

        // Assert
        var ukraineRows = (await conn.QueryAsync<(int Id, string Code)>(
            "SELECT id, code FROM public.countries WHERE name = 'Ukraine' OR code = 'UA'")).ToList();
        var regions = (await conn.QueryAsync<string>(
            "SELECT name FROM public.regions WHERE countryid = @countryId",
            new { countryId = preExistingId })).ToList();
        var matches = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.matches WHERE tournamentid = @tournamentId",
            new { tournamentId = TournamentId });

        ukraineRows.Should().ContainSingle().Which.Should().Be((preExistingId, "UKR"));
        regions.Should().BeEquivalentTo(["Donetsk Oblast", "Lviv Oblast", "Kharkiv Oblast", "Dnipropetrovsk Oblast"]);
        matches.Should().Be(MatchCount);
    }

    /// <summary>
    /// Verifies that six clubs are seeded, each with one male Waterpolo team of the same name and no birth year limit.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldCreateSixClubsWithMaleWaterpoloTeams()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var teams = (await conn.QueryAsync<SeededTeam>(@"
            SELECT t.name AS Name, c.name AS ClubName, t.sportid AS SportId, t.minbirthyear AS MinBirthYear, t.gender AS Gender
            FROM public.teams t
            JOIN public.clubs c ON c.id = t.clubid
            WHERE c.id::text LIKE '11111111-1111-1111-0238-%'")).ToList();

        // Assert
        teams.Should().HaveCount(ExpectedClubNames.Length);
        teams.Select(t => t.ClubName).Should().BeEquivalentTo(ExpectedClubNames);
        teams.Should().OnlyContain(t =>
            t.Name == t.ClubName && t.SportId == WaterpoloSportId && t.MinBirthYear == null && t.Gender == 0);
    }

    /// <summary>
    /// Verifies the single non-JIT Super League tournament: standard <c>25x20</c> configuration, Kamianske,
    /// <c>2026-12-04 17:30</c> to <c>2026-12-06 13:00</c> (UTC+2) and owned by the seed owner.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldCreateNonJitSuperleagueTournament()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var tournaments = (await conn.QueryAsync<SeededTournament>(@"
            SELECT t.sportid AS SportId, t.configurationid AS ConfigurationId, ci.name AS CityName, u.email AS OwnerEmail,
                   t.isjit AS IsJit, t.startdate AS StartDate, t.enddate AS EndDate
            FROM public.tournaments t
            JOIN public.cities ci ON ci.id = t.cityid
            JOIN public.users u ON u.id = t.ownerid
            WHERE t.name = @name",
            new { name = TournamentName })).ToList();

        // Assert
        tournaments.Should().ContainSingle();
        var tournament = tournaments[0];
        tournament.SportId.Should().Be(WaterpoloSportId);
        tournament.ConfigurationId.Should().Be(StandardConfigId);
        tournament.CityName.Should().Be("Kamianske");
        tournament.OwnerEmail.Should().Be(OwnerEmail);
        tournament.IsJit.Should().BeFalse();
        tournament.StartDate.ToUniversalTime().Should().Be(new DateTime(2026, 12, 4, 15, 30, 0, DateTimeKind.Utc));
        tournament.EndDate.Should().NotBeNull();
        tournament.EndDate!.Value.ToUniversalTime().Should().Be(new DateTime(2026, 12, 6, 11, 0, 0, DateTimeKind.Utc));
    }

    /// <summary>
    /// Verifies that 45 players and 45 roster rows are seeded for the three Group B teams.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldCreateFortyFivePlayersAndRosterRows()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var players = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.players WHERE id::text LIKE '44444444-4444-4444-0238-%'");
        var rosterTeams = (await conn.QueryAsync<Guid>(
            "SELECT teamid FROM public.playerrosters WHERE tournamentid = @tournamentId",
            new { tournamentId = TournamentId })).ToList();

        // Assert
        players.Should().Be(GroupBTeamCount * RosterSize);
        rosterTeams.Should().HaveCount(GroupBTeamCount * RosterSize);
        rosterTeams.Distinct().Should().HaveCount(GroupBTeamCount);
    }

    /// <summary>
    /// Verifies that every Group B team roster holds caps 1..15 of male players of its own club, with goalkeepers
    /// strictly on caps 1 and 13 and utility players on every other cap.
    /// </summary>
    /// <param name="teamId">The Group B team identifier.</param>
    [Theory]
    [InlineData("22222222-2222-2222-0238-000000000001")]
    [InlineData("22222222-2222-2222-0238-000000000005")]
    [InlineData("22222222-2222-2222-0238-000000000006")]
    public async Task Seed_ShouldAssignGoalkeeperToCaps1And13AndUtilityElsewhere(string teamId)
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var rows = (await conn.QueryAsync<SeededRosterRow>(@"
            SELECT pr.number AS Number, ppd.shortname AS PositionShortName, p.homeclubid AS PlayerClubId,
                   t.clubid AS TeamClubId, p.gender AS PlayerGender
            FROM public.playerrosters pr
            JOIN public.playerpositiondefinitions ppd ON ppd.id = pr.positionid
            JOIN public.players p ON p.id = pr.playerid
            JOIN public.teams t ON t.id = pr.teamid
            WHERE pr.tournamentid = @tournamentId AND pr.teamid = @teamId",
            new { tournamentId = TournamentId, teamId = Guid.Parse(teamId) })).ToList();

        // Assert
        rows.Should().HaveCount(RosterSize);
        rows.Select(r => r.Number).Should().BeEquivalentTo(Enumerable.Range(1, RosterSize));
        rows.Where(r => r.PositionShortName == GoalkeeperShortName).Select(r => r.Number).Should().BeEquivalentTo([1, 13]);
        rows.Where(r => r.Number is not (1 or 13)).Should().OnlyContain(r => r.PositionShortName == UtilityShortName);
        rows.Should().OnlyContain(r => r.PlayerClubId == r.TeamClubId && r.PlayerGender == 0);
    }

    /// <summary>
    /// Verifies that 3 matches, 90 match lineup entries (15 per team and match) and 6 tracked matches
    /// (home and guest perspectives of every match for the seed owner) are seeded.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldCreateMatchesLineupsAndTrackedMatches()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var matches = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.matches WHERE tournamentid = @tournamentId AND venue = 'Kamianske, MiKomp pool'",
            new { tournamentId = TournamentId });
        var lineupsPerTeamAndMatch = (await conn.QueryAsync<int>(@"
            SELECT COUNT(*)
            FROM public.matchlineups ml
            JOIN public.matches m ON m.id = ml.matchid
            JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
            WHERE m.tournamentid = @tournamentId
            GROUP BY ml.matchid, pr.teamid",
            new { tournamentId = TournamentId })).ToList();
        var trackedPerspectives = await conn.ExecuteScalarAsync<int>(@"
            SELECT COUNT(*)
            FROM public.usertrackedmatches utm
            JOIN public.users u ON u.id = utm.userid
            JOIN public.matches m ON m.id = utm.matchid
            WHERE u.email = @email AND m.tournamentid = @tournamentId
              AND utm.teamid IN (m.hometeamid, m.guestteamid)",
            new { email = OwnerEmail, tournamentId = TournamentId });

        // Assert
        matches.Should().Be(MatchCount);
        lineupsPerTeamAndMatch.Should().HaveCount(MatchCount * 2);
        lineupsPerTeamAndMatch.Should().OnlyContain(count => count == RosterSize);
        lineupsPerTeamAndMatch.Sum().Should().Be(MatchCount * 2 * RosterSize);
        trackedPerspectives.Should().Be(MatchCount * 2);
    }

    /// <summary>
    /// Verifies that the analysis snapshot functions (<c>get_match_analysis_context</c>, <c>get_match_analysis_lineup</c>,
    /// <c>get_system_event_definitions_by_sport</c>) return a complete snapshot for both perspectives of a seeded match.
    /// </summary>
    /// <param name="teamId">The tracked team identifier.</param>
    [Theory]
    [InlineData("22222222-2222-2222-0238-000000000001")]
    [InlineData("22222222-2222-2222-0238-000000000005")]
    public async Task AnalysisSnapshotFunctions_ShouldReturnCompleteSnapshot_ForSeededSuperleagueMatch(string teamId)
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var parameters = new { matchId = FirstMatchId, teamId = Guid.Parse(teamId) };

        // Act
        var context = (await conn.QueryAsync<AnalysisContextRow>(@"
            SELECT tournamentid AS TournamentId, tournamentname AS TournamentName, sportid AS SportId,
                   configurationid AS ConfigurationId, fieldsize AS FieldSize
            FROM public.get_match_analysis_context(@matchId, @teamId)", parameters)).ToList();
        var lineupPositions = (await conn.QueryAsync<string>(
            "SELECT positionshortname FROM public.get_match_analysis_lineup(@matchId, @teamId)", parameters)).ToList();
        var definitionCount = await conn.ExecuteScalarAsync<int>(
            "SELECT COUNT(*) FROM public.get_system_event_definitions_by_sport(@sportId)", new { sportId = WaterpoloSportId });

        // Assert
        context.Should().ContainSingle().Which.Should().Be(
            new AnalysisContextRow(TournamentId, TournamentName, WaterpoloSportId, StandardConfigId, StandardFieldSize));
        lineupPositions.Should().HaveCount(RosterSize);
        lineupPositions.Count(p => p == GoalkeeperShortName).Should().Be(2);
        lineupPositions.Count(p => p == UtilityShortName).Should().Be(RosterSize - 2);
        definitionCount.Should().Be(SystemEventDefinitionCount);
    }

    /// <summary>
    /// Verifies that the first match is scheduled between the Mariupol and Kharkiv Oblast teams.
    /// </summary>
    [Fact]
    public async Task Seed_ShouldScheduleFirstMatchBetweenMariupolAndKharkivOblastTeam()
    {
        // Arrange
        await ReapplySeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();

        // Act
        var match = await conn.QuerySingleAsync<(Guid HomeTeamId, Guid GuestTeamId, string MatchNumber, DateTime ScheduledAt)>(
            "SELECT hometeamid, guestteamid, matchnumber, scheduledat FROM public.matches WHERE id = @matchId",
            new { matchId = FirstMatchId });

        // Assert
        match.HomeTeamId.Should().Be(MariupolTeamId);
        match.GuestTeamId.Should().Be(KharkivOblastTeamId);
        match.MatchNumber.Should().Be("1");
        match.ScheduledAt.ToUniversalTime().Should().Be(new DateTime(2026, 12, 4, 17, 30, 0, DateTimeKind.Utc));
    }

    /// <summary>
    /// Resets the database (removing any seed already applied by the shared fixture) and re-applies
    /// <c>03-Infrastructure-and-Seed.sql</c> followed by <c>04-Superleague-26-27-R2-GB.sql</c>.
    /// </summary>
    private async Task ReapplySeedsAsync()
    {
        await Fixture.ResetDatabaseAsync();

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(await ReadSeedScriptAsync(BaseSeedFileName));
        await conn.ExecuteAsync(await ReadSeedScriptAsync(SuperleagueSeedFileName));
    }

    private static async Task<string> ReadSeedScriptAsync(string fileName)
    {
        var current = new DirectoryInfo(AppContext.BaseDirectory);

        while (current != null)
        {
            var candidate = Path.Combine(current.FullName, "TTA.DataAccess", "SQLScripts", fileName);
            if (File.Exists(candidate))
            {
                return await File.ReadAllTextAsync(candidate);
            }

            current = current.Parent;
        }

        throw new FileNotFoundException($"Could not locate {fileName} walking up from the test output directory.");
    }
}
