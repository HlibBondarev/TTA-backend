using Dapper;
using FluentAssertions;
using Npgsql;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for <see cref="TeamRepository"/> using a real database container.
/// </summary>
[Collection("DatabaseCollection")]
public class TeamRepositoryTests(DatabaseFixture fixture) : BaseIntegrationTest(fixture)
{
    private readonly TeamRepository _repository = new(fixture.ConnectionFactory);

    /// <summary>
    /// Verifies that a team can be successfully created and then retrieved by Club ID.
    /// </summary>
    [Fact]
    public async Task CreateTeamAsync_ShouldPersistTeam_AndRetrieveItBack()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var teamId = Guid.NewGuid();

        // Seed dependencies: Country -> Region -> City -> Club AND Sport
        await SeedTeamDependenciesAsync(clubId, sportId);

        var team = new Team
        {
            Id = teamId,
            ClubId = clubId,
            SportId = sportId,
            Name = "U-18 Boys Elite",
            MinBirthYear = 2008,
            Gender = Gender.Male,
            CreatedAt = DateTime.UtcNow
        };

        // Act
        var createdTeam = await _repository.CreateTeamAsync(team, CancellationToken.None);
        var clubTeams = (await _repository.GetByClubIdAsync(clubId, CancellationToken.None)).ToList();

        // Assert
        createdTeam.Should().NotBeNull();
        createdTeam.Name.Should().Be(team.Name);
        createdTeam.Gender.Should().Be(Gender.Male);
        // Added FK assertions
        createdTeam.ClubId.Should().Be(clubId);
        createdTeam.SportId.Should().Be(sportId);

        clubTeams.Should().ContainSingle();
        clubTeams[0].Id.Should().Be(teamId);
        clubTeams[0].MinBirthYear.Should().Be(2008);
        // Added FK assertions for retrieved collection
        clubTeams[0].ClubId.Should().Be(clubId);
        clubTeams[0].SportId.Should().Be(sportId);
    }

    /// <summary>
    /// Verifies that multiple teams can be retrieved for a single club.
    /// </summary>
    [Fact]
    public async Task GetByClubIdAsync_ShouldReturnAllTeamsForSpecificClub()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        await SeedTeamDependenciesAsync(clubId, sportId);

        var team1 = CreateTeamModel(clubId, sportId, "Alpha Team");
        var team2 = CreateTeamModel(clubId, sportId, "Beta Team");

        await _repository.CreateTeamAsync(team1, CancellationToken.None);
        await _repository.CreateTeamAsync(team2, CancellationToken.None);

        // Act
        var result = (await _repository.GetByClubIdAsync(clubId, CancellationToken.None)).ToList();

        // Assert
        result.Should().HaveCount(2);
        result.Should().Contain(t => t.Name == "Alpha Team" && t.ClubId == clubId && t.SportId == sportId);
        result.Should().Contain(t => t.Name == "Beta Team" && t.ClubId == clubId && t.SportId == sportId);
    }

    /// <summary>
    /// Verifies that <see cref="TeamRepository.GetByIdAsync"/> returns the correct team 
    /// when a record with the specified ID exists in the database.
    /// </summary>
    [Fact]
    public async Task GetByIdAsync_WhenTeamExists_ShouldReturnTeam()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        var sportId = Guid.NewGuid();
        var teamId = Guid.NewGuid();

        // Seed required parent records (Country -> Region -> City -> Club AND Sport)
        await SeedTeamDependenciesAsync(clubId, sportId);

        var expectedTeam = new Team
        {
            Id = teamId,
            ClubId = clubId,
            SportId = sportId,
            Name = "Arsenal London U-21",
            MinBirthYear = 2003,
            Gender = Gender.Male,
            CreatedAt = DateTime.UtcNow
        };

        // Persist the team first to ensure it can be retrieved
        await _repository.CreateTeamAsync(expectedTeam, CancellationToken.None);

        // Act
        var result = await _repository.GetByIdAsync(teamId, CancellationToken.None);

        // Assert
        result.Should().NotBeNull();
        result!.Id.Should().Be(expectedTeam.Id);
        result.Name.Should().Be(expectedTeam.Name);
        result.ClubId.Should().Be(expectedTeam.ClubId);
        result.SportId.Should().Be(expectedTeam.SportId);
        result.MinBirthYear.Should().Be(expectedTeam.MinBirthYear);
    }

    /// <summary>
    /// Verifies that <see cref="TeamRepository.GetByIdAsync"/> returns null 
    /// when no team record is found for the provided unique identifier.
    /// </summary>
    [Fact]
    public async Task GetByIdAsync_WhenTeamDoesNotExist_ShouldReturnNull()
    {
        // Arrange
        var nonExistentId = Guid.NewGuid();

        // Act
        var result = await _repository.GetByIdAsync(nonExistentId, CancellationToken.None);

        // Assert
        result.Should().BeNull();
    }

    #region Catalog (list) queries

    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");
    private static readonly Guid SuperLeagueTournamentId = Guid.Parse("33333333-3333-3333-0238-000000000001");
    private static readonly Guid JitTournamentId = Guid.Parse("33333333-3333-3333-3333-000000000070");
    private static readonly Guid TrainingClubId = Guid.Parse("11111111-1111-1111-1111-000000000001");
    private static readonly Guid MariupolClubId = Guid.Parse("11111111-1111-1111-0238-000000000001");
    private static readonly Guid MariupolTeamId = Guid.Parse("22222222-2222-2222-0238-000000000001");
    private static readonly Guid HomeSquadTeamId = Guid.Parse("22222222-2222-2222-1111-000000000001");
    private static readonly Guid OpponentSquadTeamId = Guid.Parse("22222222-2222-2222-2222-000000000001");
    private const int SeededTeamCount = 8;
    private static readonly Guid[] GroupBTeamIds =
    [
        Guid.Parse("22222222-2222-2222-0238-000000000001"),
        Guid.Parse("22222222-2222-2222-0238-000000000005"),
        Guid.Parse("22222222-2222-2222-0238-000000000006")
    ];

    /// <summary>
    /// Verifies that the Group B tournament lists strictly its three registered teams.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnStrictlyGroupBTeams_ForSuperLeagueTournament()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var result = (await _repository.GetByTournamentIdAsync(SuperLeagueTournamentId)).ToList();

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
        var result = (await _repository.GetByTournamentIdAsync(JitTournamentId)).ToList();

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
        var emptyTournamentId = await InsertSuperLeagueTournamentCopyAsync("Empty Cup", new DateTime(2031, 1, 1, 10, 0, 0, DateTimeKind.Utc));

        // Act
        var withoutRosters = await _repository.GetByTournamentIdAsync(emptyTournamentId);
        var unknown = await _repository.GetByTournamentIdAsync(Guid.NewGuid());

        // Assert
        withoutRosters.Should().BeEmpty();
        unknown.Should().BeEmpty();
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
        var training = (await _repository.GetByClubIdAsync(TrainingClubId)).ToList();
        var mariupol = (await _repository.GetByClubIdAsync(MariupolClubId)).ToList();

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
        var result = (await _repository.GetAllAsync()).ToList();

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
        var waterpolo = (await _repository.GetAllAsync(WaterpoloSportId)).ToList();
        var other = (await _repository.GetAllAsync(otherSportId)).ToList();
        var unknown = (await _repository.GetAllAsync(Guid.NewGuid())).ToList();

        // Assert
        waterpolo.Should().HaveCount(SeededTeamCount).And.OnlyContain(t => t.SportId == WaterpoloSportId);
        other.Should().ContainSingle().Which.Id.Should().Be(otherTeamId);
        unknown.Should().BeEmpty();
    }

    #endregion


    #region Helper Methods

    /// <summary>
    /// Seeds all necessary database records required for a Team to exist.
    /// Uses explicit transaction to satisfy deferred FK constraints and updated Sport table schema.
    /// </summary>
    private async Task SeedTeamDependenciesAsync(Guid clubId, Guid sportId)
    {
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        using var transaction = await conn.BeginTransactionAsync();

        try
        {
            var cityId = Guid.NewGuid();
            var configId = Guid.NewGuid();

            // 1. Seed Location & Club hierarchy
            await SeedCountryAsync(conn, transaction, 1, "Ukraine", "UKR");
            await SeedRegionAsync(conn, transaction, 1, "Kyiv Region", 1);
            await SeedCityAsync(conn, transaction, cityId, "Kyiv", 1);
            await SeedClubAsync(conn, transaction, clubId, "Test Athletic Club", cityId);

            // 2. Seed Sport & SportConfiguration (Updated for Issue #69 schema)
            await SeedSportAsync(conn, transaction, sportId, "Football", "FB", configId);
            await SeedSportConfigurationAsync(conn, transaction, configId, sportId);

            await transaction.CommitAsync();
        }
        catch
        {
            await transaction.RollbackAsync();
            throw;
        }
    }

    private static async Task SeedCountryAsync(NpgsqlConnection conn, NpgsqlTransaction tx, int id, string name, string code)
    {
        var sql = "INSERT INTO public.countries (id, name, code) VALUES (@id, @name, @code) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, name, code }, tx);
    }

    private static async Task SeedRegionAsync(NpgsqlConnection conn, NpgsqlTransaction tx, int id, string name, int countryId)
    {
        var sql = "INSERT INTO public.regions (id, name, countryid) VALUES (@id, @name, @countryId) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, name, countryId }, tx);
    }

    private static async Task SeedCityAsync(NpgsqlConnection conn, NpgsqlTransaction tx, Guid id, string name, int regionId)
    {
        var sql = "INSERT INTO public.cities (id, name, regionid) VALUES (@id, @name, @regionId) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, name, regionId }, tx);
    }

    private static async Task SeedClubAsync(NpgsqlConnection conn, NpgsqlTransaction tx, Guid id, string name, Guid cityId)
    {
        var sql = "INSERT INTO public.clubs (id, name, cityid, createdat) VALUES (@id, @name, @cityId, NOW()) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, name, cityId }, tx);
    }

    private static async Task SeedSportAsync(NpgsqlConnection conn, NpgsqlTransaction tx, Guid id, string name, string shortName, Guid defaultConfigId)
    {
        var sql = "INSERT INTO public.sports (id, name, shortname, defaultconfigid) VALUES (@id, @name, @shortName, @defaultConfigId) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, name, shortName, defaultConfigId }, tx);
    }

    private static async Task SeedSportConfigurationAsync(NpgsqlConnection conn, NpgsqlTransaction tx, Guid id, Guid sportId)
    {
        var sql = @"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth)
            VALUES (@id, @sportId, false, 2, 45, '25x20', 25, 12, 7, 'Playground', 25, 20) ON CONFLICT DO NOTHING";
        await conn.ExecuteAsync(sql, new { id, sportId }, tx);
    }

    private static Team CreateTeamModel(Guid clubId, Guid sportId, string name) => new()
    {
        Id = Guid.NewGuid(),
        ClubId = clubId,
        SportId = sportId,
        Name = name,
        Gender = Gender.Female,
        CreatedAt = DateTime.UtcNow
    };

    #endregion
}