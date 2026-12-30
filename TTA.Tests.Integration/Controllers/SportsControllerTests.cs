using Dapper;
using FluentAssertions;
using Npgsql;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using TTA.BusinessLogic.Features.EventDefinitions.DTOs;
using TTA.BusinessLogic.Features.SportConfigurations.DTOs;
using TTA.BusinessLogic.Features.Sports.DTOs;
using TTA.DataAccess.Enums;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// Integration tests for the <see cref="TTA.WebAPI.Controllers.SportsController"/>.
/// Validates retrieval of sports, sport configuration profiles, custom event definition management,
/// and user event preset layouts via HTTP API endpoints.
/// </summary>
public class SportsControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string BaseUrl = "/api/sports";

    #region GetAllSports Tests

    /// <summary>
    /// Verifies that <c>GET /api/sports</c> returns HTTP 200 OK with an empty list 
    /// when no sports exist in the database.
    /// </summary>
    [Fact]
    public async Task GetAllSports_ShouldReturnOkWithEmptyList_WhenNoSportsExist()
    {
        // Act
        var response = await Client.GetAsync(BaseUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<IEnumerable<SportResponse>>();
        result.Should().NotBeNull();
        result.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that <c>GET /api/sports</c> returns HTTP 200 OK with all populated sports 
    /// when sport entities exist in the database.
    /// </summary>
    [Fact]
    public async Task GetAllSports_ShouldReturnOkWithSports_WhenSportsExist()
    {
        // Arrange
        var sportId1 = Guid.NewGuid();
        var configId1 = Guid.NewGuid();
        var name1 = $"WaterPolo_{Guid.NewGuid():N}";
        await SeedSportWithConfigAsync(sportId1, name1, "WP1", configId1);

        var sportId2 = Guid.NewGuid();
        var configId2 = Guid.NewGuid();
        var name2 = $"Basketball_{Guid.NewGuid():N}";
        await SeedSportWithConfigAsync(sportId2, name2, "BB1", configId2);

        // Act
        var response = await Client.GetAsync(BaseUrl);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<IEnumerable<SportResponse>>();
        result.Should().NotBeNull();

        var sports = result!.ToList();
        sports.Should().HaveCount(2);

        sports.Should().Contain(s => s.Id == sportId1 && s.Name == name1 && s.ShortName == "WP1" && s.DefaultConfigId == configId1);
        sports.Should().Contain(s => s.Id == sportId2 && s.Name == name2 && s.ShortName == "BB1" && s.DefaultConfigId == configId2);
    }

    #endregion

    #region GetConfigurationsBySportId Tests

    /// <summary>
    /// Verifies that <c>GET /api/sports/{sportId}/configurations</c> returns HTTP 200 OK 
    /// with associated configurations when the requested sport exists in the database.
    /// </summary>
    [Fact]
    public async Task GetConfigurationsBySportId_ShouldReturnOkWithConfigurations_WhenSportExists()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        var name = $"WaterPolo_{Guid.NewGuid():N}";
        await SeedSportWithConfigAsync(sportId, name, "WP2", configId);

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{sportId}/configurations");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<IEnumerable<SportConfigurationResponse>>(JsonOptions);
        result.Should().NotBeNull();

        var configs = result!.ToList();
        configs.Should().HaveCount(1);
        configs[0].Id.Should().Be(configId);
        configs[0].SportId.Should().Be(sportId);
        configs[0].PeriodsCount.Should().Be(2);
        configs[0].PeriodDurationMinutes.Should().Be(45);
        configs[0].FieldSize.Should().Be("Standard");
        configs[0].MaxPersonalFouls.Should().BeNull();
    }

    /// <summary>
    /// Verifies that <c>GET /api/sports/{sportId}/configurations</c> returns <c>MaxPersonalFouls</c>
    /// when configured on the sport configuration record.
    /// </summary>
    [Fact]
    public async Task GetConfigurationsBySportId_ShouldReturnMaxPersonalFouls_WhenConfigured()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"WaterPolo_{Guid.NewGuid():N}", "WP3", configId);

        using (var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection())
        {
            await conn.OpenAsync();
            await conn.ExecuteAsync(
                "UPDATE public.sportconfigurations SET maxpersonalfouls = 3 WHERE id = @id",
                new { id = configId });
        }

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{sportId}/configurations");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var configs = (await response.Content.ReadFromJsonAsync<IEnumerable<SportConfigurationResponse>>(JsonOptions))!.ToList();
        configs.Should().ContainSingle().Which.MaxPersonalFouls.Should().Be(3);
    }

    /// <summary>
    /// Verifies that <c>GET /api/sports/{sportId}/configurations</c> returns HTTP 404 Not Found 
    /// when the specified sport identifier does not exist in the database.
    /// </summary>
    [Fact]
    public async Task GetConfigurationsBySportId_ShouldReturnNotFound_WhenSportDoesNotExist()
    {
        // Arrange
        var nonExistentSportId = Guid.NewGuid();

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{nonExistentSportId}/configurations");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    #endregion

    #region GetAvailableEventDefinitions Tests

    /// <summary>
    /// Verifies that <c>GET /api/sports/{sportId}/event-definitions</c> returns HTTP 200 OK
    /// with available system default and custom event definitions when an authenticated user requests them.
    /// </summary>
    [Fact]
    public async Task GetAvailableEventDefinitions_ShouldReturnOkWithDefinitions_WhenUserIsAuthenticated()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);

        await SeedUserAsync(TestUserId, "user@test.com", "Test User");

        var sysDefId = await SeedEventDefinitionAsync(sportId, "Goal", "GL", isPositive: true, ownerId: null, isShot: true, score: 1);
        var customDefId = await SeedEventDefinitionAsync(sportId, "Custom Assist", "AST", isPositive: true, ownerId: TestUserId, isShot: false, score: 0);

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{sportId}/event-definitions");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<IEnumerable<EventDefinitionResponse>>(JsonOptions);
        result.Should().NotBeNull();

        var definitions = result!.ToList();
        definitions.Should().HaveCount(2);

        var sysDef = definitions.FirstOrDefault(d => d.Id == sysDefId);
        sysDef.Should().NotBeNull();
        sysDef!.Name.Should().Be("Goal");
        sysDef.IsShot.Should().BeTrue();
        sysDef.Score.Should().Be(1);
        sysDef.FoulImpact.Should().Be(FoulImpact.None);
        sysDef.PenaltyDurationSeconds.Should().BeNull();
        sysDef.IsCustom.Should().BeFalse();

        var customDef = definitions.FirstOrDefault(d => d.Id == customDefId);
        customDef.Should().NotBeNull();
        customDef!.Name.Should().Be("Custom Assist");
        customDef.IsShot.Should().BeFalse();
        customDef.Score.Should().Be(0);
        customDef.FoulImpact.Should().Be(FoulImpact.None);
        customDef.PenaltyDurationSeconds.Should().BeNull();
        customDef.IsCustom.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that <c>GET /api/sports/{sportId}/event-definitions</c> returns HTTP 401 Unauthorized 
    /// when the request is made without authentication credentials.
    /// </summary>
    [Fact]
    public async Task GetAvailableEventDefinitions_ShouldReturnUnauthorized_WhenAuthenticationIsDisabled()
    {
        // Arrange
        var sportId = Guid.NewGuid();

        try
        {
            TestAuthHandler.IsEnabled = false;

            // Act
            var response = await Client.GetAsync($"{BaseUrl}/{sportId}/event-definitions");

            // Assert
            response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        }
        finally
        {
            TestAuthHandler.IsEnabled = true;
        }
    }

    /// <summary>
    /// Verifies that <see cref="TTA.WebAPI.Controllers.SportsController.GetAvailableEventDefinitions"/> 
    /// returns Response-Cache suppression headers (Cache-Control: no-store) in the HTTP response.
    /// </summary>
    [Fact]
    public async Task GetAvailableEventDefinitions_ShouldIncludeNoStoreCacheHeader_WhenAuthenticated()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "user@test.com", "Test User");

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{sportId}/event-definitions");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        response.Headers.CacheControl.Should().NotBeNull();
        response.Headers.CacheControl!.NoStore.Should().BeTrue();
    }

    #endregion

    #region CreateCustomEventDefinition Tests

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> returns HTTP 201 Created
    /// and persists a new custom event definition (including IsShot flag) when provided with valid request data.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldReturnCreated_WhenRequestIsValid()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "creator@test.com", "Creator User");

        var request = new CreateCustomEventDefinitionRequest(
            Id: Guid.NewGuid(),
            Name: "Custom Penalty Shot",
            ShortName: "CPS",
            IsPositive: true,
            IsShot: true,
            Score: 2
        );

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", request);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Created);
        var result = await response.Content.ReadFromJsonAsync<EventDefinitionResponse>(JsonOptions);

        result.Should().NotBeNull();
        result!.Id.Should().Be(request.Id);
        result.SportId.Should().Be(sportId);
        result.Name.Should().Be("Custom Penalty Shot");
        result.ShortName.Should().Be("CPS");
        result.IsPositive.Should().BeTrue();
        result.IsShot.Should().BeTrue();
        result.Score.Should().Be(2);
        result.FoulImpact.Should().Be(FoulImpact.None);
        result.PenaltyDurationSeconds.Should().BeNull();
        result.IsTeamEvent.Should().BeFalse();
        result.IsCustom.Should().BeTrue();
        result.IsEnabled.Should().BeFalse();

        // Verify database persistence including isshot and score column state
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var dbRecord = await conn.QuerySingleOrDefaultAsync<(string Name, string ShortName, bool IsPositive, bool IsShot, int Score, string OwnerId)>(
            "SELECT name AS Name, shortname AS ShortName, ispositive AS IsPositive, isshot AS IsShot, score AS Score, ownerid AS OwnerId FROM public.eventdefinitions WHERE id = @id",
            new { id = request.Id });

        dbRecord.Name.Should().Be("Custom Penalty Shot");
        dbRecord.ShortName.Should().Be("CPS");
        dbRecord.IsPositive.Should().BeTrue();
        dbRecord.IsShot.Should().BeTrue();
        dbRecord.Score.Should().Be(2);
        dbRecord.OwnerId.Should().Be(TestUserId);
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> accepts string-serialized
    /// <c>FoulImpact</c>, returns it as a JSON string in the HTTP response, and persists both
    /// <c>FoulImpact</c> and <c>PenaltyDurationSeconds</c> to the database.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldPersistDisciplinaryAttributes_WhenProvided()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "creator@test.com", "Creator User");

        var request = new CreateCustomEventDefinitionRequest(
            Id: Guid.NewGuid(),
            Name: "Custom Exclusion",
            ShortName: "CEX",
            IsPositive: false,
            IsShot: false,
            Score: 0,
            FoulImpact: FoulImpact.DisqualificationWithSub,
            PenaltyDurationSeconds: 18
        );

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", request, JsonOptions);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Created);

        var rawJson = await response.Content.ReadAsStringAsync();
        using (var doc = JsonDocument.Parse(rawJson))
        {
            var foulImpactElement = doc.RootElement.GetProperty("foulImpact");
            foulImpactElement.ValueKind.Should().Be(JsonValueKind.String);
            foulImpactElement.GetString().Should().Be(nameof(FoulImpact.DisqualificationWithSub));
        }

        var result = JsonSerializer.Deserialize<EventDefinitionResponse>(rawJson, JsonOptions);
        result.Should().NotBeNull();
        result!.FoulImpact.Should().Be(FoulImpact.DisqualificationWithSub);
        result.PenaltyDurationSeconds.Should().Be(18);

        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        var dbRecord = await conn.QuerySingleAsync<(int FoulImpact, int? PenaltyDurationSeconds)>(
            "SELECT foulimpact AS FoulImpact, penaltydurationseconds AS PenaltyDurationSeconds FROM public.eventdefinitions WHERE id = @id",
            new { id = request.Id });
        dbRecord.FoulImpact.Should().Be((int)FoulImpact.DisqualificationWithSub);
        dbRecord.PenaltyDurationSeconds.Should().Be(18);
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> accepts and returns the possession change as
    /// a JSON string together with the own goal flag, and that the available definitions return the same values.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldReturnPossessionChangeAndIsOwnGoal_WhenProvided()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", Guid.NewGuid());
        await SeedUserAsync(TestUserId, "creator@test.com", "Creator User");
        var payload = new
        {
            id = Guid.NewGuid(),
            name = "Custom Own Goal",
            shortName = "COG",
            isPositive = false,
            score = 1,
            possessionChange = "Lost",
            isOwnGoal = true
        };

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", payload);
        var available = await Client.GetFromJsonAsync<List<EventDefinitionResponse>>($"{BaseUrl}/{sportId}/event-definitions", JsonOptions);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Created);
        using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        document.RootElement.GetProperty("possessionChange").GetString().Should().Be(nameof(PossessionChange.Lost));
        document.RootElement.GetProperty("isOwnGoal").GetBoolean().Should().BeTrue();

        var stored = available.Should().ContainSingle(d => d.Id == payload.id).Subject;
        stored.PossessionChange.Should().Be(PossessionChange.Lost);
        stored.IsOwnGoal.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> rejects an own goal that is positive or
    /// has no score.
    /// </summary>
    /// <param name="isPositive">Whether the event is positive.</param>
    /// <param name="score">The score of the event.</param>
    [Theory]
    [InlineData(true, 1)]
    [InlineData(false, 0)]
    public async Task CreateCustomEventDefinition_ShouldReturnBadRequest_WhenOwnGoalIsInvalid(bool isPositive, int score)
    {
        // Arrange
        var request = new CreateCustomEventDefinitionRequest(
            Guid.NewGuid(), "Invalid Own Goal", "IOG", isPositive, Score: score, IsOwnGoal: true);

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{Guid.NewGuid()}/event-definitions/custom", request, JsonOptions);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> returns HTTP 400 Bad Request 
    /// when model validation fails due to empty parameters.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldReturnBadRequest_WhenValidationFails()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var invalidRequest = new CreateCustomEventDefinitionRequest(
            Id: Guid.NewGuid(),
            Name: string.Empty,
            ShortName: string.Empty,
            IsPositive: false,
            IsShot: false
        );

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", invalidRequest);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> returns HTTP 401 Unauthorized 
    /// when an anonymous user attempts to create a custom event definition.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldReturnUnauthorized_WhenAuthenticationIsDisabled()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var request = new CreateCustomEventDefinitionRequest(Guid.NewGuid(), "Foul", "FL", false, false);

        try
        {
            TestAuthHandler.IsEnabled = false;

            // Act
            var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", request);

            // Assert
            response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        }
        finally
        {
            TestAuthHandler.IsEnabled = true;
        }
    }

    /// <summary>
    /// Verifies that <c>POST /api/sports/{sportId}/event-definitions/custom</c> returns HTTP 409 Conflict 
    /// when attempting to create a custom event definition with an identifier of an existing soft-deleted record.
    /// </summary>
    [Fact]
    public async Task CreateCustomEventDefinition_ShouldReturnConflict_WhenReusingSoftDeletedId()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "creator@test.com", "Creator User");

        var customDefId = await SeedEventDefinitionAsync(sportId, "Deleted Action", "DEL", isPositive: true, ownerId: TestUserId, isSoftDeleted: true, isShot: false);

        var request = new CreateCustomEventDefinitionRequest(
            Id: customDefId,
            Name: "Attempted Reused Action",
            ShortName: "ARA",
            IsPositive: false,
            IsShot: false
        );

        // Act
        var response = await Client.PostAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/custom", request);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict);
    }

    #endregion

    #region SaveUserEventPreset Tests

    /// <summary>
    /// Verifies that <c>PUT /api/sports/{sportId}/event-definitions/preset</c> returns HTTP 200 OK
    /// and persists the user preset layout and ordering when valid event definition IDs are provided.
    /// </summary>
    [Fact]
    public async Task SaveUserEventPreset_ShouldReturnOk_WhenRequestIsValid()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "preset.user@test.com", "Preset User");

        var defId1 = await SeedEventDefinitionAsync(sportId, "Goal", "GL", isPositive: true, ownerId: null, isShot: true);
        var defId2 = await SeedEventDefinitionAsync(sportId, "Foul", "FL", isPositive: false, ownerId: null, isShot: false);

        var request = new SaveUserEventPresetRequest(new[] { defId1, defId2 });

        // Act
        var response = await Client.PutAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/preset", request);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);

        // Verify database persistence for user presets
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var presets = (await conn.QueryAsync<(string UserId, Guid EventDefinitionId, int SortOrder)>(
            "SELECT userid, eventdefinitionid, sortorder FROM public.usereventpresets WHERE userid = @userId",
            new { userId = TestUserId })).ToList();

        presets.Should().HaveCount(2);
        presets.Should().Contain(p => p.EventDefinitionId == defId1 && p.SortOrder == 0);
        presets.Should().Contain(p => p.EventDefinitionId == defId2 && p.SortOrder == 1);
    }

    /// <summary>
    /// Verifies that <c>PUT /api/sports/{sportId}/event-definitions/preset</c> returns HTTP 400 Bad Request 
    /// when the request payload fails model validation rules (e.g., null payload).
    /// </summary>
    [Fact]
    public async Task SaveUserEventPreset_ShouldReturnBadRequest_WhenPayloadIsNull()
    {
        // Arrange
        var sportId = Guid.NewGuid();

        // Act
        var response = await Client.PutAsJsonAsync<SaveUserEventPresetRequest>($"{BaseUrl}/{sportId}/event-definitions/preset", null!);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies that <c>PUT /api/sports/{sportId}/event-definitions/preset</c> returns HTTP 401 Unauthorized 
    /// when an anonymous user attempts to update event presets.
    /// </summary>
    [Fact]
    public async Task SaveUserEventPreset_ShouldReturnUnauthorized_WhenAuthenticationIsDisabled()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var request = new SaveUserEventPresetRequest(new[] { Guid.NewGuid() });

        try
        {
            TestAuthHandler.IsEnabled = false;

            // Act
            var response = await Client.PutAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/preset", request);

            // Assert
            response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        }
        finally
        {
            TestAuthHandler.IsEnabled = true;
        }
    }

    /// <summary>
    /// Verifies that <c>PUT /api/sports/{sportId}/event-definitions/preset</c> returns HTTP 409 Conflict 
    /// when the request contains an invalid, soft-deleted, or unauthorized event definition ID.
    /// </summary>
    [Fact]
    public async Task SaveUserEventPreset_ShouldReturnConflict_WhenEventDefinitionIsInvalidOrUnauthorized()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"Sport_{Guid.NewGuid():N}", "SPT", configId);
        await SeedUserAsync(TestUserId, "preset.user@test.com", "Preset User");

        var foreignUser = $"auth0|other-user-{Guid.NewGuid():N}";
        await SeedUserAsync(foreignUser, "other@test.com", "Other User");
        var foreignDefId = await SeedEventDefinitionAsync(sportId, "Foreign Action", "FRG", isPositive: true, ownerId: foreignUser, isShot: false);

        var request = new SaveUserEventPresetRequest(new[] { foreignDefId });

        // Act
        var response = await Client.PutAsJsonAsync($"{BaseUrl}/{sportId}/event-definitions/preset", request);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict);
    }

    #endregion

    #region Helper Seed Methods

    private async Task SeedUserAsync(string userId, string email, string displayName)
    {
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        const string sql = "INSERT INTO public.users (id, email, displayname, createdat) VALUES (@id, @email, @name, NOW()) ON CONFLICT (id) DO NOTHING";
        await conn.ExecuteAsync(sql, new { id = userId, email, name = displayName });
    }

    private async Task<Guid> SeedEventDefinitionAsync(
        Guid sportId,
        string name,
        string shortName,
        bool isPositive,
        string? ownerId,
        bool isSoftDeleted = false,
        bool isShot = false,
        int score = 0)
    {
        using var conn = (NpgsqlConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        var id = Guid.NewGuid();

        const string sql = @"
            INSERT INTO public.eventdefinitions (id, sportid, ownerid, name, shortname, ispositive, isshot, score, issoftdeleted, createdat)
            VALUES (@id, @sportId, @ownerId, @name, @shortName, @isPositive, @isShot, @score, @isSoftDeleted, NOW())";

        await conn.ExecuteAsync(sql, new { id, sportId, ownerId, name, shortName, isPositive, isShot, score, isSoftDeleted });
        return id;
    }

    #endregion
}