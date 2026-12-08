using Dapper;
using FluentAssertions;
using Npgsql;
using System.Data.Common;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;

namespace TTA.Tests.Integration.Repository;

/// <summary>
/// Integration tests for the <see cref="TimeAnchorRepository"/>.
/// Validates data access logic and PostgreSQL storage function integration for match timelines and batch anchor operations.
/// </summary>
public class TimeAnchorRepositoryTests : BaseIntegrationTest
{
    private readonly TimeAnchorRepository _repository;

    /// <summary>
    /// Initializes a new instance of the <see cref="TimeAnchorRepositoryTests"/> class.
    /// </summary>
    /// <param name="fixture">The shared database fixture instance.</param>
    public TimeAnchorRepositoryTests(DatabaseFixture fixture) : base(fixture)
    {
        _repository = new TimeAnchorRepository(fixture.ConnectionFactory);
    }

    #region Integration Tests

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.UpsertAsync"/> correctly persists a batch of time anchors.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldPersistNewAnchors_WhenDataIsValid()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var matchId = seed.MatchId;
        var anchor1 = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        var anchor2 = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodEnd);
        anchor2.Timestamp = anchor1.Timestamp.AddMinutes(45);

        // Act
        var result = (await _repository.UpsertAsync([anchor1, anchor2])).ToList();

        // Assert
        result.Should().NotBeNull();
        result.Should().HaveCount(2);
        result.Select(a => a.Id).Should().BeEquivalentTo([anchor1.Id, anchor2.Id]);

        var persisted1 = await _repository.GetByIdAsync(anchor1.Id);
        persisted1.Should().NotBeNull();
        persisted1!.Timestamp.Should().BeCloseTo(anchor1.Timestamp, TimeSpan.FromMilliseconds(1));

        var persisted2 = await _repository.GetByIdAsync(anchor2.Id);
        persisted2.Should().NotBeNull();
        persisted2!.Timestamp.Should().BeCloseTo(anchor2.Timestamp, TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.UpsertAsync"/> immediately returns an empty collection when passed an empty payload.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldReturnEmptyCollection_WhenPayloadIsEmpty()
    {
        // Act
        var result = await _repository.UpsertAsync([]);

        // Assert
        result.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.GetByIdAsync"/> retrieves an existing time anchor.
    /// </summary>
    [Fact]
    public async Task GetByIdAsync_ShouldReturnEntity_WhenExists()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var matchId = seed.MatchId;
        var timeAnchor = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        await _repository.UpsertAsync([timeAnchor]);

        // Act
        var result = await _repository.GetByIdAsync(timeAnchor.Id);

        // Assert
        result.Should().NotBeNull();
        result!.Id.Should().Be(timeAnchor.Id);
        result.PeriodNumber.Should().Be(timeAnchor.PeriodNumber);
        result.Type.Should().Be(timeAnchor.Type);
        result.TeamId.Should().Be(seed.HomeTeamId);
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.UpsertAsync"/> persists the team perspective of each anchor.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldPersistTeamId_ForBothTeams()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var homeAnchor = CreateAnchorModel(seed.MatchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        var guestAnchor = CreateAnchorModel(seed.MatchId, seed.GuestTeamId, 1, TimeAnchorType.PeriodStart);

        // Act
        var result = (await _repository.UpsertAsync([homeAnchor, guestAnchor])).ToList();

        // Assert
        result.Single(a => a.Id == homeAnchor.Id).TeamId.Should().Be(seed.HomeTeamId);
        result.Single(a => a.Id == guestAnchor.Id).TeamId.Should().Be(seed.GuestTeamId);
        (await _repository.GetByIdAsync(guestAnchor.Id))!.TeamId.Should().Be(seed.GuestTeamId);
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.GetMatchAnchorsAsync"/> returns both teams without a filter
    /// and only the requested team's anchors when a team filter is supplied.
    /// </summary>
    [Fact]
    public async Task GetMatchAnchorsAsync_ShouldFilterByTeam_WhenTeamIdIsSpecified()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var homeAnchor = CreateAnchorModel(seed.MatchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        var guestAnchor = CreateAnchorModel(seed.MatchId, seed.GuestTeamId, 1, TimeAnchorType.PeriodStart);
        guestAnchor.Timestamp = homeAnchor.Timestamp.AddHours(2);
        await _repository.UpsertAsync([homeAnchor, guestAnchor]);

        // Act
        var all = (await _repository.GetMatchAnchorsAsync(seed.MatchId)).ToList();
        var homeOnly = (await _repository.GetMatchAnchorsAsync(seed.MatchId, seed.HomeTeamId)).ToList();
        var guestOnly = (await _repository.GetMatchAnchorsAsync(seed.MatchId, seed.GuestTeamId)).ToList();

        // Assert
        all.Select(a => a.Id).Should().BeEquivalentTo([homeAnchor.Id, guestAnchor.Id]);
        homeOnly.Should().ContainSingle().Which.Id.Should().Be(homeAnchor.Id);
        guestOnly.Should().ContainSingle().Which.Id.Should().Be(guestAnchor.Id);
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.UpsertAsync"/> rejects (P0001) an anchor scoped to a team
    /// that does not participate in the match, persisting nothing from the batch.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001_WhenTeamDoesNotParticipateInMatch()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var validAnchor = CreateAnchorModel(seed.MatchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        var foreignAnchor = CreateAnchorModel(seed.MatchId, seed.ForeignTeamId, 1, TimeAnchorType.PeriodStart);

        // Act
        var act = async () => await _repository.UpsertAsync([validAnchor, foreignAnchor]);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");
        (await _repository.GetByIdAsync(validAnchor.Id)).Should().BeNull("the whole batch must be rolled back");
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.UpsertAsync"/> rejects (P0001) reusing an existing anchor
    /// identifier for another team perspective and leaves the original anchor untouched.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldRaiseP0001_WhenExistingAnchorIsReassignedToAnotherTeam()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var homeAnchor = CreateAnchorModel(seed.MatchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        await _repository.UpsertAsync([homeAnchor]);

        var hijack = CreateAnchorModel(seed.MatchId, seed.GuestTeamId, 2, TimeAnchorType.PeriodEnd);
        hijack.Id = homeAnchor.Id;
        var bystander = CreateAnchorModel(seed.MatchId, seed.GuestTeamId, 1, TimeAnchorType.PeriodStart);

        // Act
        var act = async () => await _repository.UpsertAsync([hijack, bystander]);

        // Assert
        (await act.Should().ThrowAsync<PostgresException>()).Which.SqlState.Should().Be("P0001");

        var persisted = await _repository.GetByIdAsync(homeAnchor.Id);
        persisted!.TeamId.Should().Be(seed.HomeTeamId);
        persisted.PeriodNumber.Should().Be(1);
        persisted.Type.Should().Be(TimeAnchorType.PeriodStart);
        (await _repository.GetByIdAsync(bystander.Id)).Should().BeNull("the whole batch must be rolled back");
    }

    /// <summary>
    /// Verifies that an idempotent re-upsert of an existing anchor for the same match and team updates it successfully.
    /// </summary>
    [Fact]
    public async Task UpsertAsync_ShouldUpdateAnchor_WhenMatchAndTeamAreUnchanged()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var anchor = CreateAnchorModel(seed.MatchId, seed.GuestTeamId, 1, TimeAnchorType.PeriodStart);
        await _repository.UpsertAsync([anchor]);
        anchor.Timestamp = anchor.Timestamp.AddSeconds(5);

        // Act
        var result = (await _repository.UpsertAsync([anchor])).ToList();

        // Assert
        result.Should().ContainSingle().Which.Timestamp.Should().BeCloseTo(anchor.Timestamp, TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.GetMatchAnchorsAsync"/> returns all anchors for a specific match.
    /// </summary>
    [Fact]
    public async Task GetMatchAnchorsAsync_ShouldReturnTimeline_ForSpecificMatch()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var matchId = seed.MatchId;

        var anchor1 = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);
        var anchor2 = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodEnd);
        // Ensure chronological difference
        anchor2.Timestamp = anchor1.Timestamp.AddMinutes(45);

        await _repository.UpsertAsync([anchor1, anchor2]);

        // Act
        var timeline = await _repository.GetMatchAnchorsAsync(matchId);

        // Assert
        var anchors = timeline.ToList();
        anchors.Should().OnlyContain(a => a.MatchId == matchId);
        anchors.Should().Contain(a => a.Id == anchor1.Id);
        anchors.Should().Contain(a => a.Id == anchor2.Id);
        anchors.FindIndex(a => a.Id == anchor1.Id)
            .Should().BeLessThan(anchors.FindIndex(a => a.Id == anchor2.Id));
    }

    /// <summary>
    /// Verifies that a time anchor is successfully removed from the database.
    /// </summary>
    [Fact]
    public async Task DeleteAsync_ShouldRemoveAnchor_WhenExists()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var matchId = seed.MatchId;
        var newAnchor = CreateAnchorModel(matchId, seed.HomeTeamId, 1, TimeAnchorType.PeriodStart);

        // Ensure record exists before deletion
        await _repository.UpsertAsync([newAnchor]);

        // Act
        var isDeleted = await _repository.DeleteAsync(newAnchor.Id);
        var deletedCheck = await _repository.GetByIdAsync(newAnchor.Id);

        // Assert
        isDeleted.Should().BeTrue("Repository must return true when the record is successfully deleted");
        deletedCheck.Should().BeNull("The record should no longer exist in the database");
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.GetMatchPeriodDurationMinutesAsync"/> retrieves the correct nominal duration when the match exists.
    /// </summary>
    [Fact]
    public async Task GetMatchPeriodDurationMinutesAsync_ShouldReturnConfiguredMinutes_WhenMatchExists()
    {
        // Arrange
        var seed = await SeedTimeAnchorEnvironmentAsync();
        var matchId = seed.MatchId;

        // Act
        var duration = await _repository.GetMatchPeriodDurationMinutesAsync(matchId);

        // Assert
        // The seed helper environment initializes a sport configuration with a 45-minute nominal period duration.
        duration.Should().Be(45);
    }

    /// <summary>
    /// Verifies that <see cref="TimeAnchorRepository.GetMatchPeriodDurationMinutesAsync"/> returns zero when the specified match does not exist.
    /// </summary>
    [Fact]
    public async Task GetMatchPeriodDurationMinutesAsync_ShouldReturnZero_WhenMatchDoesNotExist()
    {
        // Arrange
        var nonExistentMatchId = Guid.NewGuid();

        // Act
        var duration = await _repository.GetMatchPeriodDurationMinutesAsync(nonExistentMatchId);

        // Assert
        duration.Should().Be(0);
    }

    #endregion

    #region Seed Helpers

    /// <summary>
    /// Seeds the environment for integration tests.
    /// Creates the minimum required hierarchy up to a valid Match record.
    /// Uses explicit transaction to satisfy deferred FK constraints and updated Sport table schema.
    /// </summary>
    /// <returns>The created match with its home and guest teams, plus a team that does not participate in the match.</returns>
    private async Task<TimeAnchorSeed> SeedTimeAnchorEnvironmentAsync()
    {
        using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        var suffix = Guid.NewGuid().ToString("N")[..6];

        // Geography
        await conn.ExecuteAsync(@"
            INSERT INTO public.countries (name, code) 
            SELECT 'Ukraine', 'UA' WHERE NOT EXISTS (SELECT 1 FROM public.countries WHERE name = 'Ukraine')",
            transaction: transaction);
        var countryId = await conn.QuerySingleAsync<int>("SELECT id FROM public.countries WHERE name = 'Ukraine'", transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.regions (countryid, name) 
            SELECT @cid, 'Dnipro Region' WHERE NOT EXISTS (SELECT 1 FROM public.regions WHERE name = 'Dnipro Region' AND countryid = @cid)",
            new { cid = countryId }, transaction: transaction);
        var regionId = await conn.QuerySingleAsync<int>("SELECT id FROM public.regions WHERE name = 'Dnipro Region'", transaction: transaction);

        var cityId = Guid.Parse("11111111-1111-1111-1111-111111111111");
        await conn.ExecuteAsync(@"
            INSERT INTO public.cities (id, regionid, name) 
            SELECT @id, @rid, 'Dnipro' WHERE NOT EXISTS (SELECT 1 FROM public.cities WHERE id = @id)",
            new { id = cityId, rid = regionId }, transaction: transaction);

        // User
        var userId = "auth0|integration-tester";
        await conn.ExecuteAsync(@"
            INSERT INTO public.users (id, email, displayname, createdat) 
            SELECT @id, 'test@tta.com', 'Tester', NOW() WHERE NOT EXISTS (SELECT 1 FROM public.users WHERE id = @id)",
            new { id = userId }, transaction: transaction);

        // Sport & Config (Generated unique per seed execution)
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var sportName = $"Sport_{suffix}";
        var shortName = suffix[..3].ToUpper();

        await conn.ExecuteAsync(@"
            INSERT INTO public.sports (id, name, shortname, defaultconfigid) 
            VALUES (@id, @name, @shortName, @configId)",
            new { id = sportId, name = sportName, shortName, configId }, transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth) 
            VALUES (@id, @sid, false, 2, 45, '105x68', 25, 12, 7, 'Playground', 25, 20)",
            new { id = configId, sid = sportId }, transaction: transaction);

        // Transactional Data
        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@id, @cityid, @name, NOW())",
            new { id = clubId, cityid = cityId, name = $"Club_{suffix}" }, transaction: transaction);

        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, startdate, createdat) 
            VALUES (@id, @sid, @configId, @cityid, @oid, @name, NOW(), NOW())",
            new { id = tournamentId, sid = sportId, configId, cityid = cityId, oid = userId, name = $"Tournament_{suffix}" }, transaction: transaction);

        var homeTeamId = Guid.NewGuid();
        var guestTeamId = Guid.NewGuid();
        var foreignTeamId = Guid.NewGuid();
        foreach (var (id, name) in new[] { (homeTeamId, "Home"), (guestTeamId, "Guest"), (foreignTeamId, "Foreign") })
        {
            await conn.ExecuteAsync("INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @cid, @sid, @name, 0, NOW())",
                new { id, cid = clubId, sid = sportId, name = $"{name}_{suffix}" }, transaction: transaction);
        }

        var matchId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, createdat) 
            VALUES (@id, @tid, @homeTeamId, @guestTeamId, NOW(), NOW())",
            new { id = matchId, tid = tournamentId, homeTeamId, guestTeamId }, transaction: transaction);

        await transaction.CommitAsync();

        return new TimeAnchorSeed(matchId, homeTeamId, guestTeamId, foreignTeamId);
    }

    /// <summary>
    /// Identifiers produced by <see cref="SeedTimeAnchorEnvironmentAsync"/>.
    /// </summary>
    /// <param name="MatchId">The seeded match.</param>
    /// <param name="HomeTeamId">The home team of the match.</param>
    /// <param name="GuestTeamId">The guest team of the match.</param>
    /// <param name="ForeignTeamId">A team that does not participate in the match.</param>
    private sealed record TimeAnchorSeed(Guid MatchId, Guid HomeTeamId, Guid GuestTeamId, Guid ForeignTeamId);

    /// <summary>
    /// Creates a standard <see cref="TimeAnchor"/> model for testing.
    /// </summary>
    private static TimeAnchor CreateAnchorModel(Guid matchId, Guid teamId, int periodNumber, TimeAnchorType type)
    {
        return new TimeAnchor
        {
            Id = Guid.NewGuid(),
            MatchId = matchId,
            TeamId = teamId,
            PeriodNumber = periodNumber,
            Type = type,
            Timestamp = DateTime.UtcNow
        };
    }

    #endregion
}