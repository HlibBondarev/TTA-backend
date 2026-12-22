using Dapper;
using FluentAssertions;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end integration tests for the team ownership of events and presences in <c>POST api/matches/{matchId}/sync-batch</c>:
/// a stored row can move between players of its team, but never to the other team of the match.
/// </summary>
public class SyncBatchTeamOwnershipTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    /// <summary>
    /// Verifies that reusing the identifier of an event or presence of the other team returns HTTP 409 and rolls back the whole
    /// batch, leaving every stored row untouched, whichever team stored its data first.
    /// </summary>
    /// <param name="isHomeStored">Whether the stored data belongs to the home team; otherwise it belongs to the guest team.</param>
    /// <param name="reusesEventId">Whether the batch reuses the event identifier; otherwise it reuses the presence identifier.</param>
    [Theory]
    [InlineData(true, true)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(false, false)]
    public async Task SyncBatch_ShouldReturnConflictAndKeepStoredRows_WhenIdBelongsToOtherTeam(bool isHomeStored, bool reusesEventId)
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var home = StudioTimeline.Home(seed);
        var guest = StudioTimeline.Guest(seed);
        var (stored, incoming) = isHomeStored ? (home, guest) : (guest, home);
        (await SyncAsync(seed.MatchId, ToBatch(stored))).StatusCode.Should().Be(HttpStatusCode.OK);
        var before = await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory);

        var takeover = reusesEventId
            ? incoming with { OpenPlay = incoming.OpenPlay with { Id = stored.OpenPlay.Id } }
            : incoming with { Presence = incoming.Presence with { Id = stored.Presence.Id } };

        // Act
        var response = await SyncAsync(seed.MatchId, ToBatch(takeover));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict, await response.Content.ReadAsStringAsync());
        (await StudioTimeline.ReadStoredStateAsync(Fixture.ConnectionFactory)).Should().Equal(before);
    }

    /// <summary>
    /// Verifies that a stored event and presence can be reassigned to another player of the same team.
    /// </summary>
    [Fact]
    public async Task SyncBatch_ShouldReassignEventAndPresence_WhenLineupBelongsToSameTeam()
    {
        // Arrange
        var seed = await SeedAsAdminAsync();
        var home = StudioTimeline.Home(seed);
        var teammateLineupId = await GetTeammateLineupIdAsync(seed);
        (await SyncAsync(seed.MatchId, ToBatch(home))).StatusCode.Should().Be(HttpStatusCode.OK);

        var reassigned = home with
        {
            OpenPlay = home.OpenPlay with { MatchLineupId = teammateLineupId },
            Presence = home.Presence with { MatchLineupId = teammateLineupId }
        };

        // Act
        var response = await SyncAsync(seed.MatchId, ToBatch(reassigned));

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK, await response.Content.ReadAsStringAsync());
        (await ReadLineupIdsAsync(seed.MatchId)).Should().BeEquivalentTo(
        [
            (home.Locked.Id, seed.HomeLineupId),
            (home.OpenPlay.Id, teammateLineupId),
            (home.Presence.Id, teammateLineupId)
        ]);
    }

    private static MatchSyncBatchRequest ToBatch(StudioTimeline timeline) =>
        new([timeline.Locked, timeline.OpenPlay], timeline.Anchors, [timeline.Presence]);

    private async Task<MatchTimelineSeed> SeedAsAdminAsync()
    {
        await GrantGlobalAdminAsync(TestUserId);
        return await MatchTimelineSeed.CreateAsync(Fixture.ConnectionFactory);
    }

    private Task<HttpResponseMessage> SyncAsync(Guid matchId, MatchSyncBatchRequest batch) =>
        Client.PostAsJsonAsync($"/api/matches/{matchId}/sync-batch", batch, JsonOptions);

    private async Task<Guid> GetTeammateLineupIdAsync(MatchTimelineSeed seed)
    {
        const string sql = @"
            SELECT ml.id
            FROM public.matchlineups ml
            JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
            WHERE ml.matchid = @MatchId AND pr.teamid = @HomeTeamId AND ml.id <> @HomeLineupId;";

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<Guid>(sql, new { seed.MatchId, seed.HomeTeamId, seed.HomeLineupId });
    }

    private async Task<IReadOnlyList<(Guid Id, Guid LineupId)>> ReadLineupIdsAsync(Guid matchId)
    {
        const string sql = @"
            SELECT ge.id, ge.matchlineupid
            FROM public.gameevents ge
            JOIN public.matchlineups ml ON ml.id = ge.matchlineupid
            WHERE ml.matchid = @matchId
            UNION ALL
            SELECT pp.id, pp.matchlineupid
            FROM public.playerpresences pp
            JOIN public.matchlineups ml ON ml.id = pp.matchlineupid
            WHERE ml.matchid = @matchId;";

        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return (await conn.QueryAsync<(Guid, Guid)>(sql, new { matchId })).AsList();
    }
}
