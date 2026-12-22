using FluentAssertions;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Repository;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end tests of video timecodes and protocol-locked clean time through the HTTP API,
/// including raw payloads of existing clients that do not know the new fields.
/// </summary>
public class VideoTimecodeApiTests(DatabaseFixture fixture, ITestOutputHelper output) : BaseApiTest(fixture, output)
{
    private const string BaseUrl = "/api/matches";
    private const string ReviewVideoUrl = "https://video.example/match.mp4";

    /// <summary>
    /// Verifies that a protocol event created over HTTP keeps its lock, clean time and video timecode through
    /// the normalization endpoint and an update of a client that omits the new fields.
    /// </summary>
    [Fact]
    public async Task ProtocolEvent_ShouldKeepLockedTime_ThroughNormalizationAndLegacyUpdate()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        await new TimeAnchorRepository(Fixture.ConnectionFactory).UpsertAsync(
        [
            seed.CreateAnchor(seed.HomeTeamId, TimeAnchorType.PeriodStart, 0),
            seed.CreateAnchor(seed.HomeTeamId, TimeAnchorType.PeriodEnd, 960)
        ]);
        var protocolEvent = CreateProtocolPayload(seed, "00:02:30");
        var liveEvent = CreateLegacyPayload(seed, offsetSeconds: 100);

        // Act
        (await Client.PostAsJsonAsync($"{BaseUrl}/{seed.MatchId}/events", new[] { protocolEvent, liveEvent }))
            .StatusCode.Should().Be(HttpStatusCode.Created);
        (await Client.PutAsync($"{BaseUrl}/{seed.MatchId}/teams/{seed.HomeTeamId}/events/normalize-admin", null))
            .StatusCode.Should().Be(HttpStatusCode.NoContent);
        var legacyUpdate = new { seed.EventDefinitionId, matchLineupId = seed.HomeLineupId, periodNumber = 1, isLeadToGoal = true };
        (await Client.PutAsJsonAsync($"{BaseUrl}/{seed.MatchId}/events/{protocolEvent["id"]}", legacyUpdate))
            .StatusCode.Should().Be(HttpStatusCode.OK);

        // Assert
        var timeline = await Client.GetFromJsonAsync<List<GameEventResponse>>($"{BaseUrl}/{seed.MatchId}/events", JsonOptions);
        var locked = timeline!.Single(e => e.Id == (Guid)protocolEvent["id"]!);
        locked.IsLeadToGoal.Should().BeTrue();
        locked.IsNormalizedTimeLocked.Should().BeTrue();
        locked.NormalizedMatchTime.Should().Be(TimeSpan.FromSeconds(150));
        locked.VideoTimeSec.Should().Be(215.5);

        var live = timeline!.Single(e => e.Id == (Guid)liveEvent["id"]!);
        live.IsNormalizedTimeLocked.Should().BeFalse();
        live.VideoTimeSec.Should().BeNull();
        live.NormalizedMatchTime.Should().BeCloseTo(TimeSpan.FromSeconds(75), TimeSpan.FromMilliseconds(1));
    }

    /// <summary>
    /// Verifies that invalid locks and clean times are rejected with 400 before they reach the database.
    /// </summary>
    /// <param name="cleanTime">The clean time of the locked event.</param>
    [Theory]
    [InlineData(null)]
    [InlineData("-00:00:01")]
    [InlineData("1.00:00:00")]
    public async Task RecordMatchEvent_ShouldReturnBadRequest_WhenLockedCleanTimeIsInvalid(string? cleanTime)
    {
        // Arrange
        var seed = await SeedAsAdminAsync();

        // Act
        var response = await Client.PostAsJsonAsync(
            $"{BaseUrl}/{seed.MatchId}/events", new[] { CreateProtocolPayload(seed, cleanTime) });

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.BadRequest);
    }

    /// <summary>
    /// Verifies that the review video location is stored with the match result, kept by a client that omits it, and returned with the match.
    /// </summary>
    [Fact]
    public async Task RecordResult_ShouldKeepReviewVideoUrl_WhenLaterRequestOmitsIt()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var url = $"{BaseUrl}/{seed.MatchId}/result";

        // Act
        (await Client.PutAsJsonAsync(url, new { homeScore = 1, guestScore = 0, reviewVideoUrl = ReviewVideoUrl }))
            .StatusCode.Should().Be(HttpStatusCode.OK);
        (await Client.PutAsJsonAsync(url, new { homeScore = 2, guestScore = 0 }))
            .StatusCode.Should().Be(HttpStatusCode.OK);

        // Assert
        var match = await Client.GetFromJsonAsync<MatchWithDetailsResponse>($"{BaseUrl}/{seed.MatchId}", JsonOptions);
        match!.HomeScore.Should().Be(2);
        match.ReviewVideoUrl.Should().Be(ReviewVideoUrl);
    }

    private async Task<MatchTimelineSeed> SeedAsAdminAsync()
    {
        await GrantGlobalAdminAsync(TestUserId);
        return await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
    }

    private static Dictionary<string, object?> CreateLegacyPayload(MatchTimelineSeed seed, double offsetSeconds) => new()
    {
        ["id"] = Guid.NewGuid(),
        ["matchLineupId"] = seed.HomeLineupId,
        ["eventDefinitionId"] = seed.EventDefinitionId,
        ["periodNumber"] = 1,
        ["eventTimestamp"] = MatchTimelineSeed.PeriodStart.AddSeconds(offsetSeconds),
        ["isLeadToGoal"] = false
    };

    private static Dictionary<string, object?> CreateProtocolPayload(MatchTimelineSeed seed, string? cleanTime)
        => new(CreateLegacyPayload(seed, offsetSeconds: 200))
        {
            ["videoTimeSec"] = 215.5,
            ["normalizedMatchTime"] = cleanTime,
            ["isNormalizedTimeLocked"] = true
        };
}