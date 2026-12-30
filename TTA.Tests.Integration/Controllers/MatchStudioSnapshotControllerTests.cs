using Dapper;
using FluentAssertions;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using System.Net;
using System.Net.Http.Json;
using System.Text.Json;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.Tests.Integration.Infrastructure;
using TTA.WebAPI.Authorization;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end integration tests for <c>GET api/matches/{matchId}/studio-snapshot</c>, including its authorization matrix.
/// </summary>
public class MatchStudioSnapshotControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string ReviewVideoUrl = "https://video.example/studio.mp4";
    private const string WrongApiKey = "integration-test-wrong-key";

    /// <summary>
    /// Verifies that an internal caller without a user token receives the context, both lineups and the system event definitions.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldReturnBothTeams_WhenInternalKeyIsValid()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory, homeLineupCount: 3, guestLineupCount: 2);
        await SetReviewVideoUrlAsync(seeded.MatchId);

        // Act
        var response = await ExecuteAnonymouslyAsync(() => GetSnapshotAsync(seeded.MatchId, TestInternalApiKey));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<MatchStudioSnapshotResponse>(JsonOptions);
        result!.Match.Id.Should().Be(seeded.MatchId);
        result.Match.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
        result.Teams.Home.Should().Be(new MatchAnalysisTeamResponse(seeded.HomeTeamId, "Home FC"));
        result.Teams.Guest.Should().Be(new MatchAnalysisTeamResponse(seeded.GuestTeamId, "Guest FC"));
        result.Sport.Id.Should().Be(seeded.SportId);
        result.SportConfiguration.Id.Should().Be(seeded.TournamentConfigurationId);
        result.SportConfiguration.Playground.Should().Be("<svg>playground</svg>");
        result.HomeLineup.Select(p => p.Number).Should().Equal(1, 2, 3);
        result.GuestLineup.Select(p => p.Number).Should().Equal(1, 2);
        result.HomeLineup.Select(p => p.Id).Should().NotIntersectWith(result.GuestLineup.Select(p => p.Id));
        result.EventDefinitions.Select(e => e.Id).Should().BeEquivalentTo(seeded.SystemEventDefinitionIds);
        result.EventDefinitions.Where(e => e.IsTeamEvent).Select(e => e.ShortName).Should().Equal("TA");
    }

    /// <summary>
    /// Verifies the JSON contract of the data-driven event rules read by the video analyzer: the possession change is a
    /// string while the foul impact stays a number, and the goalkeeper flag and the event definition pairs are present.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldSerializeDataDrivenEventRules()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory, homeLineupCount: 3, guestLineupCount: 1);

        // Act
        var response = await GetSnapshotAsync(seeded.MatchId, TestInternalApiKey);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
        var root = document.RootElement;

        var definitions = root.GetProperty("eventDefinitions").EnumerateArray().ToDictionary(d => d.GetProperty("shortName").GetString()!);
        definitions["G"].GetProperty("possessionChange").GetString().Should().Be("Lost");
        definitions["E"].GetProperty("possessionChange").GetString().Should().Be("None");
        definitions["OG"].GetProperty("possessionChange").GetString().Should().Be("Gained");
        definitions["OG"].GetProperty("isOwnGoal").GetBoolean().Should().BeTrue();
        definitions["G"].GetProperty("isOwnGoal").GetBoolean().Should().BeFalse();
        definitions["E"].GetProperty("foulImpact").GetInt32().Should().Be(1);

        root.GetProperty("homeLineup").EnumerateArray().Select(p => p.GetProperty("isGoalkeeper").GetBoolean())
            .Should().Equal(false, false, true);

        var pairs = root.GetProperty("eventDefinitionPairs").EnumerateArray().ToList();
        pairs.Should().HaveCount(seeded.EventDefinitionPairs.Count);
        var first = seeded.EventDefinitionPairs[0];
        pairs[0].GetProperty("firstEventDefinitionId").GetGuid().Should().Be(first.FirstEventDefinitionId);
        pairs[0].GetProperty("secondEventDefinitionId").GetGuid().Should().Be(first.SecondEventDefinitionId);
        pairs[0].GetProperty("syncFieldMirrored").GetBoolean().Should().Be(first.SyncFieldMirrored);
        pairs[0].GetProperty("syncShotLocation").GetBoolean().Should().Be(first.SyncShotLocation);
        pairs[0].GetProperty("inferByProximity").GetBoolean().Should().Be(first.InferByProximity);
    }

    /// <summary>
    /// Verifies that missing lineups of one or both teams yield HTTP 200 with empty collections.
    /// </summary>
    /// <param name="homeCount">The number of home lineup entries.</param>
    /// <param name="guestCount">The number of guest lineup entries.</param>
    [Theory]
    [InlineData(2, 0)]
    [InlineData(0, 2)]
    [InlineData(0, 0)]
    public async Task GetMatchStudioSnapshot_ShouldReturnOkWithEmptyLineups_WhenLineupsAreNotEntered(int homeCount, int guestCount)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory, homeCount, guestCount);

        // Act
        var response = await GetSnapshotAsync(seeded.MatchId, TestInternalApiKey);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<MatchStudioSnapshotResponse>(JsonOptions);
        result!.HomeLineup.Should().NotBeNull().And.HaveCount(homeCount);
        result.GuestLineup.Should().NotBeNull().And.HaveCount(guestCount);
    }

    /// <summary>
    /// Verifies HTTP 404 for an unknown match and HTTP 400 for an empty match identifier.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldRejectUnknownAndEmptyMatchIds()
    {
        // Act
        var unknown = await GetSnapshotAsync(Guid.NewGuid(), TestInternalApiKey);
        var empty = await GetSnapshotAsync(Guid.Empty, TestInternalApiKey);

        // Assert
        unknown.StatusCode.Should().Be(HttpStatusCode.NotFound);
        empty.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies that a Global Admin is granted access by the user token alone.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldReturnOk_WhenUserIsGlobalAdmin()
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var response = await GetSnapshotAsync(seeded.MatchId, apiKey: null);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
    }

    /// <summary>
    /// Verifies that a server without an internal API key still serves a Global Admin, but rejects every presented key.
    /// </summary>
    /// <param name="serverKey">The unusable key configured on the server.</param>
    [Theory]
    [InlineData(null)]
    [InlineData("")]
    public async Task GetMatchStudioSnapshot_ShouldServeOnlyGlobalAdmin_WhenServerKeyIsNotConfigured(string? serverKey)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        await GrantGlobalAdminAsync(TestUserId);
        await using var unconfiguredFactory = Factory.WithWebHostBuilder(builder =>
            builder.ConfigureTestServices(services =>
                services.Configure<InternalApiKeyOptions>(options => options.ApiKey = serverKey)));
        using var client = unconfiguredFactory.CreateClient();

        // Act
        var admin = await SendAsync(client, seeded.MatchId, apiKey: null);
        var anonymousWithKey = await ExecuteAnonymouslyAsync(() => SendAsync(client, seeded.MatchId, TestInternalApiKey));

        // Assert
        admin.StatusCode.Should().Be(HttpStatusCode.OK);
        anonymousWithKey.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
    }

    /// <summary>
    /// Verifies that a regular user, the tournament owner and an Editor of both teams are forbidden without the internal key.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldReturnForbidden_WhenUserIsNotGlobalAdmin()
    {
        // Arrange
        const string editorId = "auth0|studio-editor";
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        await GrantTeamEditorAsync(editorId, seeded.HomeTeamId);
        await GrantTeamEditorAsync(editorId, seeded.GuestTeamId);

        // Act
        var regular = await GetSnapshotAsync(seeded.MatchId, apiKey: null);
        var owner = await ExecuteAsUserAsync(
            MatchAnalysisSnapshotSeeder.OwnerId, () => GetSnapshotAsync(seeded.MatchId, apiKey: null));
        var editor = await ExecuteAsUserAsync(editorId, () => GetSnapshotAsync(seeded.MatchId, apiKey: null));

        // Assert
        regular.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        owner.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        editor.StatusCode.Should().Be(HttpStatusCode.Forbidden);
    }

    /// <summary>
    /// Verifies that an anonymous caller without a key, or with a wrong or blank key, receives HTTP 401 and the key is not echoed.
    /// </summary>
    /// <param name="apiKey">The presented key, or <c>null</c> to omit the header.</param>
    [Theory]
    [InlineData(null)]
    [InlineData(WrongApiKey)]
    [InlineData("")]
    [InlineData("   ")]
    public async Task GetMatchStudioSnapshot_ShouldReturnUnauthorized_WhenCallerIsAnonymousWithoutValidKey(string? apiKey)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);

        // Act
        var response = await ExecuteAnonymouslyAsync(() => GetSnapshotAsync(seeded.MatchId, apiKey));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        (await response.Content.ReadAsStringAsync()).Should().NotContain(WrongApiKey).And.NotContain(TestInternalApiKey);
    }

    /// <summary>
    /// Verifies that an explicit invalid or blank key is rejected even for a Global Admin. The request is built directly on the
    /// test server because <see cref="HttpClient"/> does not send a header with an empty value, while a real client can.
    /// </summary>
    /// <param name="apiKey">The presented key.</param>
    [Theory]
    [InlineData(WrongApiKey)]
    [InlineData("")]
    [InlineData("   ")]
    public async Task GetMatchStudioSnapshot_ShouldFailClosed_WhenGlobalAdminPresentsInvalidKey(string apiKey)
    {
        // Arrange
        var seeded = await MatchAnalysisSnapshotSeeder.SeedAsync(Fixture.ConnectionFactory);
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var context = await Factory.Server.SendAsync(httpContext =>
        {
            httpContext.Request.Method = HttpMethods.Get;
            httpContext.Request.Path = $"/api/matches/{seeded.MatchId}/studio-snapshot";
            httpContext.Request.Headers[InternalApiKeyConstants.HeaderName] = apiKey;
        });

        // Assert
        context.Response.StatusCode.Should().Be(StatusCodes.Status403Forbidden);
    }

    private Task<HttpResponseMessage> GetSnapshotAsync(Guid matchId, string? apiKey) => SendAsync(Client, matchId, apiKey);

    private static async Task<HttpResponseMessage> SendAsync(HttpClient client, Guid matchId, string? apiKey)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, $"/api/matches/{matchId}/studio-snapshot");
        if (apiKey is not null)
        {
            request.Headers.TryAddWithoutValidation(InternalApiKeyConstants.HeaderName, apiKey);
        }

        return await client.SendAsync(request);
    }

    private async Task SetReviewVideoUrlAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(
            "UPDATE public.matches SET reviewvideourl = @ReviewVideoUrl WHERE id = @matchId", new { ReviewVideoUrl, matchId });
    }
}