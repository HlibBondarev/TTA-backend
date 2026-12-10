using Dapper;
using FluentAssertions;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.OpenApi.Any;
using Microsoft.OpenApi.Models;
using Npgsql;
using Swashbuckle.AspNetCore.Swagger;
using System.Net;
using System.Text.Json;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.DataAccess.Enums;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// Integration tests for the GameEventsController.
/// Ensures correct behavior for retrieving and deleting game events with full database dependency tracking.
/// </summary>
public class GameEventsControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string BaseUrl = "/api/gameevents";

    #region GET Tests

    /// <summary>
    /// Verifies that an existing game event can be retrieved and correctly mapped to a <see cref="GameEventResponse"/>,
    /// including spatial field coordinates, shot frame coordinates, string-serialized <see cref="FoulImpact"/>,
    /// and OpenAPI schema enum values.
    /// </summary>
    [Fact]
    public async Task GetById_ShouldReturnOk_WhenEventExists()
    {
        // Arrange
        var context = await SetupGameEventContextAsync(TestUserId);

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);

        var rawJson = await response.Content.ReadAsStringAsync();
        using (var doc = JsonDocument.Parse(rawJson))
        {
            var foulImpactElement = doc.RootElement.GetProperty("foulImpact");
            foulImpactElement.ValueKind.Should().Be(JsonValueKind.String);
            foulImpactElement.GetString().Should().Be("PersonalFoul");
        }

        var result = JsonSerializer.Deserialize<GameEventResponse>(rawJson, JsonOptions);
        result.Should().NotBeNull();
        result!.Id.Should().Be(context.EventId);
        result.EventName.Should().Be("Exclusion");
        result.Score.Should().Be(0);
        result.FoulImpact.Should().Be(FoulImpact.PersonalFoul);
        result.PenaltyDurationSeconds.Should().Be(18);
        result.PlayerNumber.Should().Be(10);
        result.LocationX.Should().Be(25.50m);
        result.LocationY.Should().Be(60.00m);
        result.ShotLocationX.Should().Be(15.25m);
        result.ShotLocationY.Should().Be(80.50m);

        var swaggerProvider = Factory.Services.GetRequiredService<ISwaggerProvider>();
        var swaggerDoc = swaggerProvider.GetSwagger("v1");

        var getOperation = swaggerDoc.Paths["/api/GameEvents/{id}"].Operations[OperationType.Get];
        var responseSchema = getOperation.Responses["200"].Content["application/json"].Schema;
        var resolvedResponseSchema = responseSchema.Reference != null
            ? swaggerDoc.Components.Schemas[responseSchema.Reference.Id]
            : responseSchema;

        var foulImpactPropertySchema = resolvedResponseSchema.Properties["foulImpact"];
        var resolvedFoulImpactSchema = foulImpactPropertySchema.Reference != null
            ? swaggerDoc.Components.Schemas[foulImpactPropertySchema.Reference.Id]
            : foulImpactPropertySchema.AllOf.FirstOrDefault()?.Reference is { } allOfRef
                ? swaggerDoc.Components.Schemas[allOfRef.Id]
                : foulImpactPropertySchema;

        resolvedFoulImpactSchema.Type.Should().Be("string");
        resolvedFoulImpactSchema.Enum.Should().AllBeOfType<OpenApiString>();
        resolvedFoulImpactSchema.Enum
            .Cast<OpenApiString>()
            .Select(v => v.Value)
            .Should().BeEquivalentTo(
            [
                nameof(FoulImpact.None),
                nameof(FoulImpact.PersonalFoul),
                nameof(FoulImpact.DisqualificationWithSub),
                nameof(FoulImpact.DisqualificationNoSub)
            ],
            options => options.WithStrictOrdering());
    }

    /// <summary>
    /// Verifies that a goal event returns a non-zero <see cref="GameEventResponse.Score"/> of 1 end to end.
    /// </summary>
    [Fact]
    public async Task GetById_ShouldReturnOkWithScore_WhenGoalEventExists()
    {
        // Arrange
        var context = await SetupGameEventContextAsync(
            TestUserId,
            eventName: "Goal",
            eventShortName: "G",
            isPositive: true,
            score: 1,
            foulImpact: FoulImpact.None,
            penaltyDurationSeconds: null);

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);

        var rawJson = await response.Content.ReadAsStringAsync();
        var result = JsonSerializer.Deserialize<GameEventResponse>(rawJson, JsonOptions);
        result.Should().NotBeNull();
        result!.Id.Should().Be(context.EventId);
        result.EventName.Should().Be("Goal");
        result.IsPositive.Should().BeTrue();
        result.Score.Should().Be(1);
        result.FoulImpact.Should().Be(FoulImpact.None);
        result.PenaltyDurationSeconds.Should().BeNull();
    }

    /// <summary>
    /// Verifies that searching for a non-existent GUID returns 404 Not Found.
    /// </summary>
    [Fact]
    public async Task GetById_ShouldReturnNotFound_WhenEventDoesNotExist()
    {
        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{Guid.NewGuid()}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    #endregion

    #region DELETE Tests

    /// <summary>
    /// Verifies that a tournament owner can delete a game event associated with their tournament.
    /// </summary>
    [Fact]
    public async Task Delete_ShouldReturnNoContent_WhenUserIsTournamentOwner()
    {
        // Arrange
        var context = await SetupGameEventContextAsync(TestUserId);

        // Act
        var response = await Client.DeleteAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NoContent);

        var exists = await CheckIfEventExists(context.EventId);
        exists.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that a user who does not own the tournament is forbidden from deleting the event.
    /// </summary>
    [Fact]
    public async Task Delete_ShouldReturnForbidden_WhenUserIsNotOwner()
    {
        // Arrange
        var context = await SetupGameEventContextAsync("auth0|different-owner-id");

        // Act
        var response = await Client.DeleteAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Forbidden);
    }

    /// <summary>
    /// Verifies that a Global Admin can delete a game event of a tournament owned by another user.
    /// </summary>
    [Fact]
    public async Task Delete_ShouldReturnNoContent_WhenUserIsGlobalAdmin()
    {
        // Arrange
        var context = await SetupGameEventContextAsync("auth0|different-owner-id");
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var response = await Client.DeleteAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NoContent);
        (await CheckIfEventExists(context.EventId)).Should().BeFalse();
    }

    /// <summary>
    /// Verifies that a team-level Editor of the event's team (not the tournament owner) is forbidden from deleting it
    /// and the event is preserved.
    /// </summary>
    [Fact]
    public async Task Delete_ShouldReturnForbidden_WhenUserIsOnlyTeamEditor()
    {
        // Arrange
        var context = await SetupGameEventContextAsync("auth0|different-owner-id");
        await GrantTeamEditorAsync(TestUserId, await GetHomeTeamIdAsync(context.MatchId));

        // Act
        var response = await Client.DeleteAsync($"{BaseUrl}/{context.EventId}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        (await CheckIfEventExists(context.EventId)).Should().BeTrue();
    }

    /// <summary>
    /// Verifies that deleting a non-existent event returns 404 Not Found.
    /// </summary>
    [Fact]
    public async Task Delete_ShouldReturnNotFound_WhenEventDoesNotExist()
    {
        // Act
        var response = await Client.DeleteAsync($"{BaseUrl}/{Guid.NewGuid()}");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    #endregion

    #region Helpers

    /// <summary>
    /// Directly queries the database to verify the deletion of a record.
    /// </summary>
    private async Task<bool> CheckIfEventExists(Guid eventId)
    {
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        var count = await conn.ExecuteScalarAsync<long>(
            "SELECT COUNT(*) FROM public.gameevents WHERE id = @id",
            new { id = eventId });
        return count > 0;
    }

    /// <summary>
    /// Retrieves the home team identifier of a match.
    /// </summary>
    private async Task<Guid> GetHomeTeamIdAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<Guid>("SELECT hometeamid FROM public.matches WHERE id = @matchId", new { matchId });
    }

    /// <summary>
    /// Seeds the necessary database records to create a valid GameEvent context.
    /// Manually populates the full hierarchy up to GameEvent within an explicit transaction
    /// to satisfy foreign key constraints and updated Sport table schema.
    /// </summary>
    /// <param name="ownerId">The unique identifier of the tournament owner.</param>
    /// <param name="eventName">The name of the seeded event definition.</param>
    /// <param name="eventShortName">The short name of the seeded event definition.</param>
    /// <param name="isPositive">Indicates whether the seeded event definition is positive.</param>
    /// <param name="score">The point value of the seeded event definition.</param>
    /// <param name="foulImpact">The disciplinary foul impact of the seeded event definition.</param>
    /// <param name="penaltyDurationSeconds">The team penalty duration in seconds, if applicable.</param>
    /// <returns>A tuple containing the IDs of the created entities (TournamentId, MatchId, EventId).</returns>
    private async Task<(Guid TournamentId, Guid MatchId, Guid EventId)> SetupGameEventContextAsync(
        string ownerId,
        string eventName = "Exclusion",
        string eventShortName = "EX",
        bool isPositive = false,
        int score = 0,
        FoulImpact foulImpact = FoulImpact.PersonalFoul,
        int? penaltyDurationSeconds = 18)
    {
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var transaction = await conn.BeginTransactionAsync();

        var suffix = Guid.NewGuid().ToString("N")[..6];

        // 1. Geography
        var countryId = await conn.ExecuteScalarAsync<int>(
            @"INSERT INTO public.countries (name, code, createdat) VALUES (@name, @code, NOW())
              ON CONFLICT (code) DO UPDATE SET name = EXCLUDED.name
              RETURNING id",
            new { name = $"Country_{suffix}", code = suffix[..3].ToUpper() }, transaction: transaction);

        var regionId = await conn.ExecuteScalarAsync<int>(
            "INSERT INTO public.regions (countryid, name) VALUES (@cId, @name) RETURNING id",
            new { cId = countryId, name = "Integration Region" }, transaction: transaction);

        var cityId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.cities (id, regionid, name) VALUES (@id, @rId, 'Integration City')",
            new { id = cityId, rId = regionId }, transaction: transaction);

        // 2. User
        await conn.ExecuteAsync(@"
            INSERT INTO public.users (id, email, displayname, createdat) 
            VALUES (@id, @email, @name, NOW()) 
            ON CONFLICT (id) DO NOTHING",
            new { id = ownerId, email = $"{suffix}@tta-test.com", name = "Test Developer" }, transaction: transaction);

        // 3. Sport & Configuration
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var shortName = $"S_{suffix}";

        await conn.ExecuteAsync(@"
            INSERT INTO public.sports (id, name, shortname, defaultconfigid) 
            VALUES (@id, @name, @shortName, @configId)",
            new { id = sportId, name = $"Sport_{suffix}", shortName, configId }, transaction: transaction);

        await conn.ExecuteAsync(@"
            INSERT INTO public.sportconfigurations (id, sportid, usescleantime, periodscount, perioddurationminutes, fieldsize, rosterlimit, lineuplimit, activeplayerslimit, playground, fieldlength, fieldwidth) 
            VALUES (@id, @sId, true, 2, 45, 'Standard', 11, 11, 7, 'Playground', 25, 20)",
            new { id = configId, sId = sportId }, transaction: transaction);

        // 4. Tournament
        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, startdate, createdat) 
            VALUES (@id, @sId, @cId, @cityId, @owner, 'Integration Tournament', NOW(), NOW())",
            new { id = tournamentId, sId = sportId, cId = configId, cityId, owner = ownerId }, transaction: transaction);

        // 5. Club & Teams
        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@id, @cityId, 'Test Club', NOW())",
            new { id = clubId, cityId }, transaction: transaction);

        var homeId = Guid.NewGuid();
        var guestId = Guid.NewGuid();
        await conn.ExecuteAsync(@"INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @clubId, @sId, 'Home', 0, NOW())",
            new { id = homeId, clubId, sId = sportId }, transaction: transaction);
        await conn.ExecuteAsync(@"INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@id, @clubId, @sId, 'Guest', 0, NOW())",
            new { id = guestId, clubId, sId = sportId }, transaction: transaction);

        // 6. Match
        var matchId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, matchnumber, createdat) 
            VALUES (@id, @tId, @hId, @gId, NOW(), 'M-001', NOW())",
            new { id = matchId, tId = tournamentId, hId = homeId, gId = guestId }, transaction: transaction);

        // 7. Player, Position & Roster
        var playerId = Guid.NewGuid();
        await conn.ExecuteAsync(@"INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat) 
            VALUES (@id, @clubId, 'Integration', 'Player', '1990-01-01', 0, NOW())", new { id = playerId, clubId }, transaction: transaction);

        var posId = Guid.NewGuid();
        await conn.ExecuteAsync(@"INSERT INTO public.playerpositiondefinitions (id, sportid, name, shortname) VALUES (@id, @sId, 'Forward', 'FW')",
            new { id = posId, sId = sportId }, transaction: transaction);

        var rosterId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat) 
            VALUES (@id, @pId, @tId, @teamId, 10, @posId, NOW())",
            new { id = rosterId, pId = playerId, tId = tournamentId, teamId = homeId, posId }, transaction: transaction);

        // 8. Lineup
        var lineupId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid) 
            VALUES (@id, @mId, @rId, 10, @posId)",
            new { id = lineupId, mId = matchId, rId = rosterId, posId }, transaction: transaction);

        // 9. Event Definition & Game Event (seeding LocationX, LocationY, ShotLocationX, ShotLocationY)
        var defId = Guid.NewGuid();
        await conn.ExecuteAsync(@"INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, score, foulimpact, penaltydurationseconds, createdat) 
            VALUES (@id, @sId, @name, @shortName, @isPositive, true, @score, @foulImpact, @penaltyDurationSeconds, NOW())",
            new
            {
                id = defId,
                sId = sportId,
                name = eventName,
                shortName = eventShortName,
                isPositive,
                score,
                foulImpact = (int)foulImpact,
                penaltyDurationSeconds
            }, transaction: transaction);

        var eventId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.gameevents (id, matchlineupid, eventdefinitionid, periodnumber, eventtimestamp, isleadtogoal, locationx, locationy, shotlocationx, shotlocationy, createdat) 
            VALUES (@id, @lId, @dId, 1, @ts, false, 25.50, 60.00, 15.25, 80.50, NOW())",
            new { id = eventId, lId = lineupId, dId = defId, ts = DateTime.UtcNow.AddMinutes(-5) }, transaction: transaction);

        await transaction.CommitAsync();

        return (tournamentId, matchId, eventId);
    }

    #endregion
}