using FluentAssertions;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.Tests.Integration.Infrastructure;
using TTA.WebAPI.Authorization;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end integration tests for <c>GET api/matches/{matchId}/teams/{teamId}/analysis-snapshot</c>.
/// </summary>
public class MatchAnalysisSnapshotControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string BaseUrl = "/api/matches";

    /// <summary>
    /// Verifies the full snapshot is returned to an internal caller without a user token and contains only domain data.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnOkWithFullSnapshot_WhenTeamParticipates()
    {
        // Arrange
        TestAuthHandler.IsEnabled = false;
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory, homeLineupCount: 2);

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{seeded.MatchId}/teams/{seeded.HomeTeamId}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<MatchAnalysisSnapshotResponse>(JsonOptions);
        result.Should().NotBeNull();
        result!.Match.Id.Should().Be(seeded.MatchId);
        result.Teams.Home.Id.Should().Be(seeded.HomeTeamId);
        result.Teams.Guest.Id.Should().Be(seeded.GuestTeamId);
        result.Teams.Tracked.Id.Should().Be(seeded.HomeTeamId);
        result.Teams.Opponent.Id.Should().Be(seeded.GuestTeamId);
        result.Sport.Id.Should().Be(seeded.SportId);
        result.Sport.ShortName.Should().Be("SNP");
        result.SportConfiguration.Id.Should().Be(seeded.TournamentConfigurationId);
        result.SportConfiguration.Playground.Should().Be("<svg>playground</svg>");
        result.SportConfiguration.ShotMap.Should().Be("<svg>shotmap</svg>");
        result.Lineup.Should().HaveCount(2);
        result.Lineup.Select(l => l.PositionShortName).Should().Equal("CF", "D");
        result.EventDefinitions.Select(e => e.Id).Should().BeEquivalentTo(seeded.SystemEventDefinitionIds);
        result.EventDefinitionPairs.Should().BeEquivalentTo(seeded.EventDefinitionPairs, options => options.WithStrictOrdering());

        var raw = await response.Content.ReadAsStringAsync();
        raw.Should().NotContainAny("promptCode", "capColorHint");
    }

    /// <summary>
    /// Verifies the opponent is resolved correctly when the guest team is tracked.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldTrackGuestTeam_WhenGuestTeamIdRequested()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{seeded.MatchId}/teams/{seeded.GuestTeamId}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<MatchAnalysisSnapshotResponse>(JsonOptions);
        result!.Teams.Tracked.Id.Should().Be(seeded.GuestTeamId);
        result.Teams.Opponent.Id.Should().Be(seeded.HomeTeamId);
        result.Lineup.Should().HaveCount(1);
    }

    /// <summary>
    /// Verifies an empty lineup yields HTTP 200 with an empty lineup collection (not 404).
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnOkWithEmptyLineup_WhenTeamHasNoLineupEntries()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory, homeLineupCount: 0);

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{seeded.MatchId}/teams/{seeded.HomeTeamId}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<MatchAnalysisSnapshotResponse>(JsonOptions);
        result!.Lineup.Should().NotBeNull().And.BeEmpty();
    }

    /// <summary>
    /// Verifies HTTP 404 is returned when the match does not exist.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnNotFound_WhenMatchDoesNotExist()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{Guid.NewGuid()}/teams/{seeded.HomeTeamId}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    /// <summary>
    /// Verifies HTTP 404 is returned when the team does not participate in the match.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnNotFound_WhenTeamIsNotParticipant()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{seeded.MatchId}/teams/{seeded.ExternalTeamId}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    /// <summary>
    /// Verifies HTTP 400 is returned when an empty team identifier is supplied.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnBadRequest_WhenTeamIdIsEmpty()
    {
        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/{Guid.NewGuid()}/teams/{Guid.Empty}/analysis-snapshot");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies HTTP 401 is returned when the internal API key header is missing, even for an authenticated user.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnUnauthorized_WhenHeaderIsMissing()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await Client.GetAsync(SnapshotUrl(seeded));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies HTTP 401 is returned when the internal API key header is blank.
    /// </summary>
    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnUnauthorized_WhenHeaderIsBlank(string apiKey)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync(SnapshotUrl(seeded), apiKey);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies HTTP 401 is returned for a wrong key and that the key is not echoed in the response.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnUnauthorized_WhenKeyIsWrong()
    {
        // Arrange
        const string wrongKey = "integration-test-wrong-key";
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync(SnapshotUrl(seeded), wrongKey);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        var body = await response.Content.ReadAsStringAsync();
        body.Should().NotContain(wrongKey).And.NotContain(TestInternalApiKey);
        response.Headers.ToString().Should().NotContain(wrongKey).And.NotContain(TestInternalApiKey);
    }

    /// <summary>
    /// Verifies a user JWT alone (no internal key) does not grant access.
    /// </summary>
    [Fact]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnUnauthorized_WhenOnlyUserTokenIsPresent()
    {
        // Arrange
        TestAuthHandler.IsEnabled = true;
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await GetSnapshotAsync(SnapshotUrl(seeded), apiKey: null);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies the endpoint fails closed (HTTP 401) when the server has no internal API key configured,
    /// even if the caller presents a value.
    /// </summary>
    [Theory]
    [InlineData(null)]
    [InlineData("")]
    public async Task GetMatchAnalysisSnapshot_ShouldReturnUnauthorized_WhenServerKeyIsNotConfigured(string? serverKey)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        await using var unconfiguredFactory = Factory.WithWebHostBuilder(builder =>
            builder.ConfigureTestServices(services =>
                services.Configure<InternalApiKeyOptions>(options => options.ApiKey = serverKey)));
        using var client = unconfiguredFactory.CreateClient();

        // Act
        var withTestKey = await SendSnapshotRequestAsync(client, SnapshotUrl(seeded), TestInternalApiKey);
        var withServerValue = await SendSnapshotRequestAsync(client, SnapshotUrl(seeded), serverKey);

        // Assert
        withTestKey.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        withServerValue.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies the internal API key does not grant access to user-protected endpoints.
    /// </summary>
    [Fact]
    public async Task UserProtectedEndpoint_ShouldReturnUnauthorized_WhenOnlyInternalKeyIsPresent()
    {
        // Arrange
        TestAuthHandler.IsEnabled = false;

        // Act
        var response = await GetSnapshotAsync($"{BaseUrl}/catch");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies unrelated anonymous endpoints keep working without the internal API key.
    /// </summary>
    [Fact]
    public async Task AnonymousEndpoint_ShouldReturnOk_WithoutInternalKey()
    {
        // Arrange
        TestAuthHandler.IsEnabled = false;
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await Client.GetAsync($"{BaseUrl}/{seeded.MatchId}/teams/{seeded.HomeTeamId}/lineup");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
    }

    private static string SnapshotUrl(SeededMatchAnalysis seeded) =>
        $"{BaseUrl}/{seeded.MatchId}/teams/{seeded.HomeTeamId}/analysis-snapshot";

    private Task<HttpResponseMessage> GetSnapshotAsync(string url, string? apiKey = TestInternalApiKey) =>
        SendSnapshotRequestAsync(Client, url, apiKey);

    private static async Task<HttpResponseMessage> SendSnapshotRequestAsync(HttpClient client, string url, string? apiKey)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, url);
        if (apiKey is not null)
        {
            request.Headers.TryAddWithoutValidation(InternalApiKeyConstants.HeaderName, apiKey);
        }

        return await client.SendAsync(request);
    }
}
