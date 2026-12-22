using Dapper;
using FluentAssertions;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.Tests.Integration.Infrastructure;
using TTA.WebAPI.Authorization;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end integration tests for <c>POST api/matches/{matchId}/studio-publish</c>: replacement of the published teams,
/// clean time normalization, preservation of unpublished data, atomic rollback and the authorization matrix.
/// </summary>
public class MatchStudioPublishControllerTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string ReviewVideoUrl = "https://video.example/studio.mp4";

    /// <summary>
    /// Verifies that a dual-team publish stores the whole timeline and metadata, keeps protocol-locked clean time
    /// and interpolates the clean time of open-play events of both teams.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldStoreAndNormalizeBothTeams_WhenDualTeamPayloadIsValid()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var home = StudioTimeline.Home(seed);
        var guest = StudioTimeline.Guest(seed);
        var request = StudioTimeline.ToRequest(home, guest) with
        {
            HomeScore = 12, GuestScore = 9, Temperature = 26.5, ReviewVideoUrl = ReviewVideoUrl
        };

        // Act
        var result = await PublishSuccessfullyAsync(seed.MatchId, request);

        // Assert
        result.MatchId.Should().Be(seed.MatchId);
        result.PublishedTeamIds.Should().Equal(seed.HomeTeamId, seed.GuestTeamId);
        result.NormalizedTeamIds.Should().Equal(seed.HomeTeamId, seed.GuestTeamId);
        result.SyncedEventIds.Should().BeEquivalentTo(request.Events.Select(e => e.Id));
        result.SyncedAnchorIds.Should().BeEquivalentTo(request.Anchors.Select(a => a.Id));
        result.SyncedPresenceIds.Should().BeEquivalentTo(request.Presences.Select(p => p.Id));
        (result.HomeScore, result.GuestScore, result.ReviewVideoUrl).Should().Be((12, 9, ReviewVideoUrl));

        (await ReadEventsAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            new StoredEvent(home.Locked.Id, seed.HomeLineupId, 150, true, home.Locked.VideoTimeSec),
            new StoredEvent(home.OpenPlay.Id, seed.HomeLineupId, 205, false, home.OpenPlay.VideoTimeSec),
            new StoredEvent(guest.Locked.Id, seed.GuestLineupId, 300, true, guest.Locked.VideoTimeSec),
            new StoredEvent(guest.OpenPlay.Id, seed.GuestLineupId, 125, false, guest.OpenPlay.VideoTimeSec)
        ]);
        (await ReadVideoTimesAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            .. request.Anchors.Select(a => (a.Id, a.VideoTimeSec, (double?)null)),
            .. request.Presences.Select(p => (p.Id, p.TimeInVideoSec, p.TimeOutVideoSec))
        ]);
        (await ReadMetadataAsync(seed.MatchId)).Should().Be((12, 9, 26.5, ReviewVideoUrl));
    }

    /// <summary>
    /// Verifies that publishing the same payload twice stores the same timeline, and that a later payload replaces edited,
    /// removed and added entities, including an event whose protocol lock was released.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldReplacePreviousTimeline_WhenRepublished()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var home = StudioTimeline.Home(seed);
        var guest = StudioTimeline.Guest(seed);
        var original = StudioTimeline.ToRequest(home, guest);
        await PublishSuccessfullyAsync(seed.MatchId, original);
        var firstEvents = await ReadEventsAsync(seed.MatchId);

        var unlocked = home.Locked with { NormalizedMatchTime = null, IsNormalizedTimeLocked = false };
        var added = StudioTimeline.CreateEvent(seed.GuestLineupId, seed.EventDefinitionId, offsetSeconds: 460);
        var edited = original with
        {
            Events = [unlocked, guest.Locked, added],
            Presences = [home.Presence with { TimeOutVideoSec = 100 }]
        };

        // Act
        await PublishSuccessfullyAsync(seed.MatchId, original);
        var repeatedEvents = await ReadEventsAsync(seed.MatchId);
        await PublishSuccessfullyAsync(seed.MatchId, edited);

        // Assert
        repeatedEvents.Should().BeEquivalentTo(firstEvents);
        (await ReadEventsAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            new StoredEvent(unlocked.Id, seed.HomeLineupId, 120, false, unlocked.VideoTimeSec),
            new StoredEvent(guest.Locked.Id, seed.GuestLineupId, 300, true, guest.Locked.VideoTimeSec),
            new StoredEvent(added.Id, seed.GuestLineupId, 480, false, added.VideoTimeSec)
        ]);
        (await ReadVideoTimesAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            .. original.Anchors.Select(a => (a.Id, a.VideoTimeSec, (double?)null)),
            (home.Presence.Id, home.Presence.TimeInVideoSec, 100)
        ]);
    }

    /// <summary>
    /// Verifies that a single-team publish replaces only that team and leaves every stored row of the opponent untouched.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldKeepOpponentUntouched_WhenOnlyOneTeamIsPublished()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        await PublishSuccessfullyAsync(seed.MatchId, StudioTimeline.ToRequest(StudioTimeline.Home(seed), StudioTimeline.Guest(seed)));
        var guestBefore = await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.GuestTeamId);
        var newHome = StudioTimeline.Home(seed);

        // Act
        var result = await PublishSuccessfullyAsync(seed.MatchId, StudioTimeline.ToRequest(newHome));

        // Assert
        result.PublishedTeamIds.Should().Equal(seed.HomeTeamId);
        result.NormalizedTeamIds.Should().Equal(seed.HomeTeamId);
        guestBefore.Should().HaveCount(7);
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.GuestTeamId)).Should().Equal(guestBefore);
        (await ReadEventsAsync(seed.MatchId)).Where(e => e.LineupId == seed.HomeLineupId).Select(e => e.Id)
            .Should().BeEquivalentTo([newHome.Locked.Id, newHome.OpenPlay.Id]);
    }

    /// <summary>
    /// Verifies that omitted scores, temperature and review video location keep their stored values and are returned.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldKeepStoredMetadata_WhenItIsOmitted()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var request = StudioTimeline.ToRequest(StudioTimeline.Home(seed));
        await PublishSuccessfullyAsync(
            seed.MatchId, request with { HomeScore = 7, GuestScore = 6, Temperature = 27, ReviewVideoUrl = ReviewVideoUrl });

        // Act
        var result = await PublishSuccessfullyAsync(seed.MatchId, request);

        // Assert
        (result.HomeScore, result.GuestScore, result.ReviewVideoUrl).Should().Be((7, 6, ReviewVideoUrl));
        (await ReadMetadataAsync(seed.MatchId)).Should().Be((7, 6, 27d, ReviewVideoUrl));
    }

    /// <summary>
    /// Verifies that disabled normalization stores unlocked events without clean time and does not require anchors.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldSkipNormalization_WhenNormalizeTimeIsFalse()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var home = StudioTimeline.Home(seed);

        // Act
        var result = await PublishSuccessfullyAsync(
            seed.MatchId, StudioTimeline.ToRequest(home) with { Anchors = [], NormalizeTime = false });

        // Assert
        result.NormalizedTeamIds.Should().BeEmpty();
        (await ReadEventsAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            new StoredEvent(home.Locked.Id, seed.HomeLineupId, 150, true, home.Locked.VideoTimeSec),
            new StoredEvent(home.OpenPlay.Id, seed.HomeLineupId, null, false, home.OpenPlay.VideoTimeSec)
        ]);
    }

    /// <summary>
    /// Verifies that an empty payload clears the published team.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldClearPublishedTeam_WhenPayloadIsEmpty()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        await PublishSuccessfullyAsync(seed.MatchId, StudioTimeline.ToRequest(StudioTimeline.Home(seed)));

        // Act
        await PublishSuccessfullyAsync(seed.MatchId, new PublishMatchStudioRequest([seed.HomeTeamId], [], [], []));

        // Assert
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.HomeTeamId)).Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that concurrent publishes of the same payload all succeed and store the timeline once.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldSucceed_WhenSamePayloadIsPublishedConcurrently()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var request = StudioTimeline.ToRequest(StudioTimeline.Home(seed), StudioTimeline.Guest(seed));

        // Act
        var responses = await Task.WhenAll(Enumerable.Range(0, 4).Select(_ => PublishAsync(seed.MatchId, request)));

        // Assert
        responses.Select(r => r.StatusCode).Should().AllBeEquivalentTo(HttpStatusCode.OK);
        (await ReadEventsAsync(seed.MatchId)).Should().HaveCount(4);
    }

    /// <summary>
    /// Verifies that every rejected payload returns HTTP 409 and leaves all stored rows of all matches exactly as they were,
    /// although the payload also carries new metadata and valid replacements.
    /// </summary>
    /// <param name="violation">The rule violated by the payload.</param>
    [Theory]
    [InlineData(Violation.UnlockedEventInPeriodWithoutAnchors)]
    [InlineData(Violation.UnknownEventDefinition)]
    [InlineData(Violation.DuplicateEventId)]
    [InlineData(Violation.TeamOutsideMatch)]
    [InlineData(Violation.EventOfUnpublishedTeam)]
    [InlineData(Violation.AnchorOfUnpublishedTeam)]
    [InlineData(Violation.PresenceOfUnpublishedTeam)]
    [InlineData(Violation.LineupOfAnotherMatch)]
    [InlineData(Violation.EventIdOfAnotherMatch)]
    [InlineData(Violation.AnchorIdOfAnotherMatch)]
    [InlineData(Violation.PresenceIdOfAnotherMatch)]
    [InlineData(Violation.EventIdOfUnpublishedTeam)]
    [InlineData(Violation.AnchorIdOfUnpublishedTeam)]
    [InlineData(Violation.PresenceIdOfUnpublishedTeam)]
    public async Task PublishMatchStudio_ShouldReturnConflictAndRollBack_WhenPayloadIsRejected(Violation violation)
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var foreignSeed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        var guest = StudioTimeline.Guest(seed);
        var foreign = StudioTimeline.Home(foreignSeed);
        await PublishSuccessfullyAsync(seed.MatchId, StudioTimeline.ToRequest(StudioTimeline.Home(seed), guest) with { HomeScore = 1, GuestScore = 1 });
        await PublishSuccessfullyAsync(foreignSeed.MatchId, StudioTimeline.ToRequest(foreign));
        var before = await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory);

        var valid = StudioTimeline.ToRequest(StudioTimeline.Home(seed)) with
        {
            HomeScore = 99, GuestScore = 98, Temperature = 1, ReviewVideoUrl = "https://video.example/rejected.mp4"
        };

        // Act
        var response = await PublishAsync(seed.MatchId, Violate(valid, violation, seed, guest, foreign));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict, await response.Content.ReadAsStringAsync());
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory)).Should().Equal(before);
        await PublishSuccessfullyAsync(seed.MatchId, valid);
    }

    /// <summary>
    /// Verifies HTTP 404 for an unknown match and HTTP 400 for payloads rejected by validation or model binding.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldRejectUnknownMatchAndInvalidPayload()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var valid = StudioTimeline.ToRequest(StudioTimeline.Home(seed));

        // Act
        var unknownMatch = await PublishAsync(Guid.NewGuid(), valid);
        var duplicateTeams = await PublishAsync(seed.MatchId, valid with { TeamIds = [seed.HomeTeamId, seed.HomeTeamId] });
        var singleScore = await PublishAsync(seed.MatchId, valid with { HomeScore = 3 });
        var missingCollections = await Client.PostAsJsonAsync(PublishUrl(seed.MatchId), new { teamIds = new[] { seed.HomeTeamId } });

        // Assert
        unknownMatch.StatusCode.Should().Be(HttpStatusCode.NotFound);
        duplicateTeams.StatusCode.Should().Be(HttpStatusCode.BadRequest);
        singleScore.StatusCode.Should().Be(HttpStatusCode.BadRequest);
        missingCollections.StatusCode.Should().Be(HttpStatusCode.BadRequest);
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.HomeTeamId)).Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that the tournament owner, an Editor of both teams and a regular user receive HTTP 403, that an anonymous caller
    /// receives HTTP 401 with or without the internal API key, and that nothing is stored.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldBeRestrictedToGlobalAdmin()
    {
        // Arrange
        const string editorId = "auth0|studio-editor";
        var seed = await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
        await GrantTeamEditorAsync(editorId, seed.HomeTeamId);
        await GrantTeamEditorAsync(editorId, seed.GuestTeamId);
        var request = StudioTimeline.ToRequest(StudioTimeline.Home(seed));

        // Act
        var regular = await PublishAsync(seed.MatchId, request);
        var owner = await ExecuteAsUserAsync(MatchAnalysisSnapshotSeeder.OwnerId, () => PublishAsync(seed.MatchId, request));
        var editor = await ExecuteAsUserAsync(editorId, () => PublishAsync(seed.MatchId, request));
        var anonymous = await ExecuteAnonymouslyAsync(() => PublishAsync(seed.MatchId, request));
        var internalKeyOnly = await ExecuteAnonymouslyAsync(() => PublishAsync(seed.MatchId, request, TestInternalApiKey));

        // Assert
        regular.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        owner.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        editor.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        anonymous.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        internalKeyOnly.StatusCode.Should().Be(HttpStatusCode.Unauthorized);
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory, seed.HomeTeamId)).Should().BeEmpty();
    }

    /// <summary>
    /// The rule violated by a rejected publish payload.
    /// </summary>
    public enum Violation
    {
        /// <summary>An unlocked event is placed in a period without anchors, so normalization fails after the upsert.</summary>
        UnlockedEventInPeriodWithoutAnchors,

        /// <summary>An event references an event definition that does not exist.</summary>
        UnknownEventDefinition,

        /// <summary>Two events share one identifier.</summary>
        DuplicateEventId,

        /// <summary>A published team does not play the match.</summary>
        TeamOutsideMatch,

        /// <summary>An event belongs to the participating team that is not published.</summary>
        EventOfUnpublishedTeam,

        /// <summary>An anchor belongs to the participating team that is not published.</summary>
        AnchorOfUnpublishedTeam,

        /// <summary>A presence belongs to the participating team that is not published.</summary>
        PresenceOfUnpublishedTeam,

        /// <summary>An event references a lineup entry of another match.</summary>
        LineupOfAnotherMatch,

        /// <summary>An event reuses the identifier of an event of another match.</summary>
        EventIdOfAnotherMatch,

        /// <summary>An anchor reuses the identifier of an anchor of another match.</summary>
        AnchorIdOfAnotherMatch,

        /// <summary>A presence reuses the identifier of a presence of another match.</summary>
        PresenceIdOfAnotherMatch,

        /// <summary>An event reuses the identifier of an event of the team that is not published.</summary>
        EventIdOfUnpublishedTeam,

        /// <summary>An anchor reuses the identifier of an anchor of the team that is not published.</summary>
        AnchorIdOfUnpublishedTeam,

        /// <summary>A presence reuses the identifier of a presence of the team that is not published.</summary>
        PresenceIdOfUnpublishedTeam
    }

    private static PublishMatchStudioRequest Violate(
        PublishMatchStudioRequest valid, Violation violation, MatchTimelineSeed seed, StudioTimeline guest, StudioTimeline foreign)
    {
        var gameEvent = StudioTimeline.CreateEvent(seed.HomeLineupId, seed.EventDefinitionId, offsetSeconds: 50);
        var anchor = valid.Anchors.First();
        var presence = valid.Presences.First();

        PublishMatchStudioRequest WithEvent(CreateGameEventRequest added) => valid with { Events = [.. valid.Events, added] };
        PublishMatchStudioRequest WithAnchorId(Guid id) => valid with { Anchors = [anchor with { Id = id }, .. valid.Anchors.Skip(1)] };

        return violation switch
        {
            Violation.UnlockedEventInPeriodWithoutAnchors => WithEvent(gameEvent with { PeriodNumber = 2 }),
            Violation.UnknownEventDefinition => WithEvent(gameEvent with { EventDefinitionId = Guid.NewGuid() }),
            Violation.DuplicateEventId => WithEvent(gameEvent with { Id = valid.Events.First().Id }),
            Violation.TeamOutsideMatch => valid with { TeamIds = [seed.HomeTeamId, foreign.TeamId] },
            Violation.EventOfUnpublishedTeam => WithEvent(gameEvent with { MatchLineupId = seed.GuestLineupId }),
            Violation.AnchorOfUnpublishedTeam => valid with { Anchors = [.. valid.Anchors, anchor with { Id = Guid.NewGuid(), TeamId = seed.GuestTeamId }] },
            Violation.PresenceOfUnpublishedTeam => valid with { Presences = [presence with { MatchLineupId = seed.GuestLineupId }] },
            Violation.LineupOfAnotherMatch => WithEvent(gameEvent with { MatchLineupId = foreign.LineupId }),
            Violation.EventIdOfAnotherMatch => WithEvent(gameEvent with { Id = foreign.OpenPlay.Id }),
            Violation.AnchorIdOfAnotherMatch => WithAnchorId(foreign.Anchors[0].Id),
            Violation.PresenceIdOfAnotherMatch => valid with { Presences = [presence with { Id = foreign.Presence.Id }] },
            Violation.EventIdOfUnpublishedTeam => WithEvent(gameEvent with { Id = guest.OpenPlay.Id }),
            Violation.AnchorIdOfUnpublishedTeam => WithAnchorId(guest.Anchors[0].Id),
            Violation.PresenceIdOfUnpublishedTeam => valid with { Presences = [presence with { Id = guest.Presence.Id }] },
            _ => throw new ArgumentOutOfRangeException(nameof(violation), violation, null)
        };
    }

    private async Task<MatchTimelineSeed> SeedAsAdminAsync()
    {
        await GrantGlobalAdminAsync(TestUserId);
        return await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
    }

    private static string PublishUrl(Guid matchId) => $"/api/matches/{matchId}/studio-publish";

    private async Task<HttpResponseMessage> PublishAsync(Guid matchId, PublishMatchStudioRequest request, string? apiKey = null)
    {
        using var message = new HttpRequestMessage(HttpMethod.Post, PublishUrl(matchId))
        {
            Content = JsonContent.Create(request, options: JsonOptions)
        };
        if (apiKey is not null)
        {
            message.Headers.Add(InternalApiKeyConstants.HeaderName, apiKey);
        }

        return await Client.SendAsync(message);
    }

    private async Task<PublishMatchStudioResponse> PublishSuccessfullyAsync(Guid matchId, PublishMatchStudioRequest request)
    {
        var response = await PublishAsync(matchId, request);
        response.StatusCode.Should().Be(HttpStatusCode.OK, await response.Content.ReadAsStringAsync());

        return (await response.Content.ReadFromJsonAsync<PublishMatchStudioResponse>(JsonOptions))!;
    }

    private async Task<IReadOnlyList<StoredEvent>> ReadEventsAsync(Guid matchId)
    {
        const string sql = @"
            SELECT ge.id AS Id, ge.matchlineupid AS LineupId,
                   ROUND(EXTRACT(EPOCH FROM ge.normalizedmatchtime), 3)::DOUBLE PRECISION AS CleanSeconds,
                   ge.isnormalizedtimelocked AS IsLocked, ge.videotimesec AS VideoTimeSec
            FROM public.gameevents ge
            JOIN public.matchlineups ml ON ml.id = ge.matchlineupid
            WHERE ml.matchid = @matchId;";

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return (await conn.QueryAsync<StoredEvent>(sql, new { matchId })).AsList();
    }

    private async Task<IReadOnlyList<(Guid Id, double? Start, double? End)>> ReadVideoTimesAsync(Guid matchId)
    {
        const string sql = @"
            SELECT ta.id, ta.videotimesec, NULL::DOUBLE PRECISION FROM public.timeanchors ta WHERE ta.matchid = @matchId
            UNION ALL
            SELECT pp.id, pp.timeinvideosec, pp.timeoutvideosec
            FROM public.playerpresences pp
            JOIN public.matchlineups ml ON ml.id = pp.matchlineupid
            WHERE ml.matchid = @matchId;";

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return (await conn.QueryAsync<(Guid, double?, double?)>(sql, new { matchId })).AsList();
    }

    private async Task<(int? HomeScore, int? GuestScore, double? Temperature, string? ReviewVideoUrl)> ReadMetadataAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<(int?, int?, double?, string?)>(
            "SELECT homescore, guestscore, temperature, reviewvideourl FROM public.matches WHERE id = @matchId", new { matchId });
    }

    private sealed record StoredEvent(Guid Id, Guid LineupId, double? CleanSeconds, bool IsLocked, double? VideoTimeSec);
}