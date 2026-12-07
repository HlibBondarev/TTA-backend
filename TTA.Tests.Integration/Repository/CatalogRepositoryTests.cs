using Dapper;
using FluentAssertions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the catalog PostgreSQL functions (<c>get_tournaments</c>, <c>get_tournament_teams</c>,
/// <c>get_clubs</c>, <c>get_club_by_id</c>, <c>get_teams</c>, <c>get_teams_by_club</c>) and the repository methods
/// that call them, verified against the seeded <c>03</c> + <c>04</c> Super League 2026/27 R2 Group B data.
/// </summary>
public class CatalogRepositoryTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");
    private static readonly Guid SuperLeagueTournamentId = Guid.Parse("33333333-3333-3333-0238-000000000001");
    private static readonly Guid JitTournamentId = Guid.Parse("33333333-3333-3333-3333-000000000070");
    private static readonly Guid JitAltTournamentId = Guid.Parse("33333333-3333-3333-3333-000000000071");
    private static readonly Guid TrainingClubId = Guid.Parse("11111111-1111-1111-1111-000000000001");
    private static readonly Guid MariupolClubId = Guid.Parse("11111111-1111-1111-0238-000000000001");
    private static readonly Guid MariupolTeamId = Guid.Parse("22222222-2222-2222-0238-000000000001");
    private static readonly Guid HomeSquadTeamId = Guid.Parse("22222222-2222-2222-1111-000000000001");
    private static readonly Guid OpponentSquadTeamId = Guid.Parse("22222222-2222-2222-2222-000000000001");

    private static readonly Guid[] GroupBTeamIds =
    [
        Guid.Parse("22222222-2222-2222-0238-000000000001"),
        Guid.Parse("22222222-2222-2222-0238-000000000005"),
        Guid.Parse("22222222-2222-2222-0238-000000000006")
    ];

    private const int SeededClubCount = 7;
    private const int SeededTeamCount = 8;

    private readonly TournamentRepository _tournaments = new(fixture.ConnectionFactory);
    private readonly ClubRepository _clubs = new(fixture.ConnectionFactory);
    private readonly TeamRepository _teams = new(fixture.ConnectionFactory);

    /// <summary>
    /// Verifies that JIT Quick Match tournaments are hidden by default, leaving only the Super League tournament.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldHideJitTournaments_ByDefault()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var result = (await _tournaments.GetAllAsync(cancellationToken: CancellationToken.None)).ToList();

        // Assert
        result.Should().ContainSingle().Which.Id.Should().Be(SuperLeagueTournamentId);
    }

    /// <summary>
    /// Verifies that <c>includeJit: true</c> adds both JIT sandboxes, newest tournaments first.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldIncludeJitTournaments_WhenIncludeJitIsTrue()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var result = (await _tournaments.GetAllAsync(includeJit: true)).ToList();

        // Assert
        result.Select(t => t.Id).Should().BeEquivalentTo([SuperLeagueTournamentId, JitTournamentId, JitAltTournamentId]);
        result.Should().BeInDescendingOrder(t => t.StartDate);
    }

    /// <summary>
    /// Verifies that tournaments are ordered by start date descending and then by name ascending.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldOrderByStartDateDescendingThenNameAscending()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        var sameStart = new DateTime(2031, 1, 1, 10, 0, 0, DateTimeKind.Utc);
        var zetaId = await InsertTournamentCopyAsync("Zeta Cup", sameStart);
        var alphaId = await InsertTournamentCopyAsync("Alpha Cup", sameStart);

        // Act
        var result = (await _tournaments.GetAllAsync()).ToList();

        // Assert
        result.Select(t => t.Id).Should().Equal(alphaId, zetaId, SuperLeagueTournamentId);
    }

    /// <summary>
    /// Verifies that the sport filter keeps matching tournaments only, and that an unknown sport yields an empty list.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldFilterBySport()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        var otherSportId = await SeedOtherSportAsync();

        // Act
        var waterpolo = (await _tournaments.GetAllAsync(WaterpoloSportId, true)).ToList();
        var other = (await _tournaments.GetAllAsync(otherSportId, true)).ToList();
        var unknown = (await _tournaments.GetAllAsync(Guid.NewGuid(), true)).ToList();

        // Assert
        waterpolo.Should().HaveCount(3).And.OnlyContain(t => t.SportId == WaterpoloSportId);
        other.Should().BeEmpty();
        unknown.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that the Group B tournament lists strictly its three registered teams.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnStrictlyGroupBTeams_ForSuperLeagueTournament()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var result = (await _teams.GetByTournamentIdAsync(SuperLeagueTournamentId)).ToList();

        // Assert
        result.Select(t => t.Id).Should().BeEquivalentTo(GroupBTeamIds);
        result.Should().BeInAscendingOrder(t => t.Name, StringComparer.Ordinal);
    }

    /// <summary>
    /// Verifies that a JIT tournament lists its two sandbox teams exactly once each despite many roster rows.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnDistinctTeams_ForJitTournament()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var result = (await _teams.GetByTournamentIdAsync(JitTournamentId)).ToList();

        // Assert
        result.Select(t => t.Id).Should().BeEquivalentTo([HomeSquadTeamId, OpponentSquadTeamId]);
        result.Select(t => t.Name).Should().Equal("Home Squad", "Opponent Squad");
    }

    /// <summary>
    /// Verifies that a tournament without rosters and an unknown tournament both yield an empty list.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnEmpty_WhenTournamentHasNoRostersOrDoesNotExist()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        var emptyTournamentId = await InsertTournamentCopyAsync("Empty Cup", new DateTime(2031, 1, 1, 10, 0, 0, DateTimeKind.Utc));

        // Act
        var withoutRosters = await _teams.GetByTournamentIdAsync(emptyTournamentId);
        var unknown = await _teams.GetByTournamentIdAsync(Guid.NewGuid());

        // Assert
        withoutRosters.Should().BeEmpty();
        unknown.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that all seeded clubs are returned in the same order PostgreSQL sorts them by name.
    /// </summary>
    [Fact]
    public async Task GetClubs_ShouldReturnAllSeededClubsOrderedByName()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var expectedOrder = (await conn.QueryAsync<Guid>("SELECT id FROM public.clubs ORDER BY name ASC")).ToList();

        // Act
        var result = (await _clubs.GetAllAsync()).ToList();

        // Assert
        result.Should().HaveCount(SeededClubCount);
        result.Select(c => c.Id).Should().Equal(expectedOrder);
        result.Should().Contain(c => c.Id == TrainingClubId && c.Name == "TTA Training Club");
        result.Should().Contain(c => c.Id == MariupolClubId && c.Name == "SHVSM VC \"Mariupol\"");
    }

    /// <summary>
    /// Verifies that a club is found by identifier and an unknown identifier yields null.
    /// </summary>
    [Fact]
    public async Task GetClubById_ShouldReturnClub_WhenItExists_AndNullOtherwise()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var existing = await _clubs.GetByIdAsync(MariupolClubId);
        var missing = await _clubs.GetByIdAsync(Guid.NewGuid());

        // Assert
        existing.Should().NotBeNull();
        existing!.Name.Should().Be("SHVSM VC \"Mariupol\"");
        missing.Should().BeNull();
    }

    /// <summary>
    /// Verifies that the club teams query returns the seeded teams of a club ordered by name.
    /// </summary>
    [Fact]
    public async Task GetTeamsByClub_ShouldReturnSeededTeamsOrderedByName()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var training = (await _teams.GetByClubIdAsync(TrainingClubId)).ToList();
        var mariupol = (await _teams.GetByClubIdAsync(MariupolClubId)).ToList();

        // Assert
        training.Select(t => t.Name).Should().Equal("Home Squad", "Opponent Squad");
        mariupol.Should().ContainSingle().Which.Id.Should().Be(MariupolTeamId);
    }

    /// <summary>
    /// Verifies that the team catalog returns every seeded team when no sport filter is given.
    /// </summary>
    [Fact]
    public async Task GetTeams_ShouldReturnAllSeededTeams_WhenNoSportFilterIsGiven()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var expectedOrder = (await conn.QueryAsync<Guid>("SELECT id FROM public.teams ORDER BY name ASC")).ToList();

        // Act
        var result = (await _teams.GetAllAsync()).ToList();

        // Assert
        result.Should().HaveCount(SeededTeamCount);
        result.Select(t => t.Id).Should().Equal(expectedOrder);
    }

    /// <summary>
    /// Verifies that the sport filter keeps only the teams of the requested sport.
    /// </summary>
    [Fact]
    public async Task GetTeams_ShouldFilterBySport()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();
        var otherSportId = await SeedOtherSportAsync();
        var otherTeamId = Guid.NewGuid();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(
            "INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @clubId, @sportId, 'Other Sport Team', 0, NOW())",
            new { id = otherTeamId, clubId = TrainingClubId, sportId = otherSportId });

        // Act
        var waterpolo = (await _teams.GetAllAsync(WaterpoloSportId)).ToList();
        var other = (await _teams.GetAllAsync(otherSportId)).ToList();
        var unknown = (await _teams.GetAllAsync(Guid.NewGuid())).ToList();

        // Assert
        waterpolo.Should().HaveCount(SeededTeamCount).And.OnlyContain(t => t.SportId == WaterpoloSportId);
        other.Should().ContainSingle().Which.Id.Should().Be(otherTeamId);
        unknown.Should().BeEmpty();
    }

    private async Task<Guid> SeedOtherSportAsync()
    {
        var sportId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, "Football", "FB", Guid.NewGuid());
        return sportId;
    }

    private async Task<Guid> InsertTournamentCopyAsync(string name, DateTime startDate)
    {
        var id = Guid.NewGuid();
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, isjit, startdate, createdat)
            SELECT @id, sportid, configurationid, cityid, ownerid, @name, FALSE, @startDate, NOW()
            FROM public.tournaments WHERE id = @sourceId",
            new { id, name, startDate, sourceId = SuperLeagueTournamentId });
        return id;
    }
}
