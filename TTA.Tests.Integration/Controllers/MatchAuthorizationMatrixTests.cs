using Dapper;
using FluentAssertions;
using System.Data.Common;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.Rosters.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.DataAccess.Enums;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end integration tests for the write-authorization matrix:
/// <list type="bullet">
///   <item><description>Official tournaments: only the tournament owner or a Global Admin may write; team-level Editors may not.</description></item>
///   <item><description>Quick Matches: only the match creator or a Global Admin may write; other users, share recipients and the sandbox owner may not.</description></item>
///   <item><description>JIT sandbox tournaments and rosters: only the sandbox owner or a Global Admin may write.</description></item>
///   <item><description>Cross-match ID hijacking on events, event updates, presence initialization and substitutions is rejected.</description></item>
/// </list>
/// </summary>
public class MatchAuthorizationMatrixTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private const string MatchesUrl = "api/Matches";
    private const string TournamentsUrl = "api/Tournaments";

    #region Official Tournament Matches

    /// <summary>
    /// Verifies that the tournament owner, holding no team-level policy and no Global role, can run the whole
    /// match workflow: catch, anchors, team events, presences, substitution, sync-batch, normalization, result and analytics.
    /// </summary>
    [Fact]
    public async Task OfficialMatchWrites_ShouldSucceed_WhenUserIsOwnerWithoutTeamPolicy()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(TestUserId);

        // Act
        var results = await ExecuteMatchWorkflowAsync(scenario);

        // Assert
        AssertAllSucceeded(results);
    }

    /// <summary>
    /// Verifies that a Global Admin can run the whole match workflow on a tournament owned by another user.
    /// </summary>
    [Fact]
    public async Task OfficialMatchWrites_ShouldSucceed_WhenUserIsGlobalAdmin()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var results = await ExecuteMatchWorkflowAsync(scenario);

        // Assert
        AssertAllSucceeded(results);
    }

    /// <summary>
    /// Verifies that a team-level Editor of both teams (not the owner, not a Global Admin) is forbidden
    /// from every official match write endpoint and that nothing is persisted.
    /// </summary>
    [Fact]
    public async Task OfficialMatchWrites_ShouldReturnForbidden_WhenUserIsOnlyTeamEditor()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));
        await GrantTeamEditorAsync(TestUserId, scenario.HomeTeamId);
        await GrantTeamEditorAsync(TestUserId, scenario.GuestTeamId);

        // Act
        var results = await ExecuteMatchWorkflowAsync(scenario);

        // Assert
        AssertAllForbidden(results);
        await AssertNoMatchDataPersistedAsync(scenario.MatchId);
    }

    /// <summary>
    /// Verifies that a user without any rights receives 403 Forbidden when catching an official match.
    /// </summary>
    [Fact]
    public async Task CatchMatch_ShouldReturnForbidden_WhenUserIsNotOwnerOrAdmin()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));

        // Act
        var response = await Client.PostAsync($"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/catch", null);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Forbidden);
    }

    #endregion

    #region Official Tournament Rosters

    /// <summary>
    /// Verifies that the tournament owner (holding no team-level policy) can add and remove roster players.
    /// </summary>
    [Fact]
    public async Task RosterWrites_ShouldSucceed_WhenUserIsOwnerWithoutTeamPolicy()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(TestUserId);

        // Act
        var addResponse = await AddFreeAgentToHomeRosterAsync(scenario);
        var removeResponse = await Client.DeleteAsync(RosterPlayerUrl(scenario, scenario.FreeAgentPlayerId));

        // Assert
        addResponse.StatusCode.Should().Be(HttpStatusCode.Created, await addResponse.Content.ReadAsStringAsync());
        removeResponse.StatusCode.Should().Be(HttpStatusCode.NoContent);
    }

    /// <summary>
    /// Verifies that a Global Admin can add players to the roster of a tournament owned by another user.
    /// </summary>
    [Fact]
    public async Task RosterWrites_ShouldSucceed_WhenUserIsGlobalAdmin()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var response = await AddFreeAgentToHomeRosterAsync(scenario);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Created, await response.Content.ReadAsStringAsync());
    }

    /// <summary>
    /// Verifies that a team-level Editor of the team (not the owner, not a Global Admin) is forbidden
    /// from adding and removing roster players.
    /// </summary>
    [Fact]
    public async Task RosterWrites_ShouldReturnForbidden_WhenUserIsOnlyTeamEditor()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));
        await GrantTeamEditorAsync(TestUserId, scenario.HomeTeamId);

        // Act
        var addResponse = await AddFreeAgentToHomeRosterAsync(scenario);
        var removeResponse = await Client.DeleteAsync(RosterPlayerUrl(scenario, scenario.HomePlayerId));

        // Assert
        addResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        removeResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
    }

    #endregion

    #region Quick Matches

    /// <summary>
    /// Verifies that the Quick Match creator can run the whole match workflow on their own match,
    /// and that recording the result keeps them recorded as the creator.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldSucceed_WhenUserIsCreator()
    {
        // Arrange
        var creatorId = NewUserId("quick-creator");
        var scenario = await CreateQuickMatchAsync(creatorId);

        // Act
        var results = await ExecuteAsUserAsync(creatorId, () => ExecuteMatchWorkflowAsync(scenario));

        // Assert
        AssertAllSucceeded(results);
        (await GetCreatedByUserIdAsync(scenario.MatchId)).Should().Be(creatorId);
    }

    /// <summary>
    /// Verifies that a Global Admin can run the whole match workflow on another user's Quick Match.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldSucceed_WhenUserIsGlobalAdmin()
    {
        // Arrange
        var scenario = await CreateQuickMatchAsync(NewUserId("quick-creator"));
        await GrantGlobalAdminAsync(TestUserId);

        // Act
        var results = await ExecuteMatchWorkflowAsync(scenario);

        // Assert
        AssertAllSucceeded(results);
    }

    /// <summary>
    /// Verifies that another Quick Start user is forbidden from every write endpoint of someone else's Quick Match,
    /// even though both use the same shared sandbox teams.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldReturnForbidden_WhenUserIsAnotherQuickStartUser()
    {
        // Arrange
        var scenario = await CreateQuickMatchAsync(NewUserId("quick-creator"));
        var otherUserId = NewUserId("quick-other");
        await CreateQuickMatchAsync(otherUserId, scenario.SportId, scenario.ConfigurationId);

        // Act
        var results = await ExecuteAsUserAsync(otherUserId, () => ExecuteMatchWorkflowAsync(scenario));

        // Assert
        AssertAllForbidden(results);
        await AssertNoMatchDataPersistedAsync(scenario.MatchId);
    }

    /// <summary>
    /// Verifies that a user the Quick Match was shared with can see it in their tracked matches and stop tracking it,
    /// but has no write access to it.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldReturnForbidden_WhenUserIsShareRecipient()
    {
        // Arrange
        var creatorId = NewUserId("quick-creator");
        var scenario = await CreateQuickMatchAsync(creatorId);
        var (recipientId, recipientEmail) = await SeedUserAsync("share-recipient");

        var shareResponse = await ExecuteAsUserAsync(creatorId, () => Client.PostAsJsonAsync(
            $"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/catch/add-user",
            new AddUserToTrackedMatchRequest(recipientEmail)));
        shareResponse.StatusCode.Should().Be(HttpStatusCode.OK, await shareResponse.Content.ReadAsStringAsync());

        // Act
        var trackedResponse = await ExecuteAsUserAsync(recipientId, () => Client.GetAsync($"{MatchesUrl}/catch"));
        var results = await ExecuteAsUserAsync(recipientId, () => ExecuteMatchWorkflowAsync(scenario));
        var uncatchResponse = await ExecuteAsUserAsync(recipientId, () =>
            Client.DeleteAsync($"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/catch"));

        // Assert
        var tracked = await trackedResponse.Content.ReadFromJsonAsync<List<MatchWithDetailsResponse>>(JsonOptions);
        tracked.Should().ContainSingle(m => m.Id == scenario.MatchId)
            .Which.TrackedTeamId.Should().Be(scenario.HomeTeamId);

        AssertAllForbidden(results);
        await AssertNoMatchDataPersistedAsync(scenario.MatchId);
        uncatchResponse.StatusCode.Should().Be(HttpStatusCode.OK);
    }

    /// <summary>
    /// Verifies that the owner of the shared JIT sandbox tournament gets no write access to users' Quick Matches.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldReturnForbidden_WhenUserIsSandboxOwner()
    {
        // Arrange
        var scenario = await CreateQuickMatchAsync(NewUserId("quick-creator"));

        // Act
        var results = await ExecuteAsUserAsync(scenario.TournamentOwnerId, () => ExecuteMatchWorkflowAsync(scenario));

        // Assert
        AssertAllForbidden(results);
    }

    /// <summary>
    /// Verifies that a Quick Match without a recorded creator (legacy data) fails closed:
    /// nobody but a Global Admin may modify it.
    /// </summary>
    [Fact]
    public async Task QuickMatchWrites_ShouldAllowOnlyGlobalAdmin_WhenCreatorIsMissing()
    {
        // Arrange
        var creatorId = NewUserId("quick-creator");
        var scenario = await CreateQuickMatchAsync(creatorId);
        await ClearCreatedByUserIdAsync(scenario.MatchId);
        var resultUrl = $"{MatchesUrl}/{scenario.MatchId}/result";
        var request = new RecordMatchResultRequest(1, 0, null);

        // Act
        var creatorResponse = await ExecuteAsUserAsync(creatorId, () => Client.PutAsJsonAsync(resultUrl, request));
        var ownerResponse = await ExecuteAsUserAsync(scenario.TournamentOwnerId, () => Client.PutAsJsonAsync(resultUrl, request));
        await GrantGlobalAdminAsync(TestUserId);
        var adminResponse = await Client.PutAsJsonAsync(resultUrl, request);

        // Assert
        creatorResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        ownerResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        adminResponse.StatusCode.Should().Be(HttpStatusCode.OK, await adminResponse.Content.ReadAsStringAsync());
    }

    /// <summary>
    /// Verifies that a Quick Match creator may not modify the shared JIT sandbox: its rosters, its metadata,
    /// or its schedule.
    /// </summary>
    [Fact]
    public async Task JitSandboxWrites_ShouldReturnForbidden_WhenUserIsQuickMatchCreator()
    {
        // Arrange
        var creatorId = NewUserId("quick-creator");
        var scenario = await CreateQuickMatchAsync(creatorId);
        var freeAgentId = await SeedFreeAgentAsync(scenario.ClubId);

        // Act
        var responses = await ExecuteAsUserAsync(creatorId, () => ExecuteJitSandboxWritesAsync(scenario, freeAgentId));

        // Assert
        responses.Should().OnlyContain(r => r.StatusCode == HttpStatusCode.Forbidden);
    }

    #endregion

    #region Cross-Match Hijacking

    /// <summary>
    /// Verifies that a match manager cannot record events in their match against a lineup entry of another match:
    /// both the match-wide and the team-scoped route consistently return 409 Conflict.
    /// </summary>
    [Fact]
    public async Task RecordMatchEvent_ShouldReturnConflict_WhenLineupBelongsToAnotherMatch()
    {
        // Arrange
        var target = await SeedOfficialMatchAsync(TestUserId);
        var foreign = await SeedOfficialMatchAsync(TestUserId);
        var request = CreateEvent(foreign.HomeLineupId, target.DefinitionId, DateTime.UtcNow.AddMinutes(-5));

        // Act
        var adminRouteResponse = await Client.PostAsJsonAsync($"{MatchesUrl}/{target.MatchId}/events", new[] { request });
        var teamRouteResponse = await Client.PostAsJsonAsync(
            $"{MatchesUrl}/{target.MatchId}/teams/{target.HomeTeamId}/events", new[] { request with { Id = Guid.NewGuid() } });

        // Assert
        adminRouteResponse.StatusCode.Should().Be(HttpStatusCode.Conflict);
        teamRouteResponse.StatusCode.Should().Be(HttpStatusCode.Conflict);
        (await CountMatchEventsAsync(foreign.MatchId)).Should().Be(0);
        (await CountMatchEventsAsync(target.MatchId)).Should().Be(0);
    }

    /// <summary>
    /// Verifies that the team-scoped route rejects a lineup entry of the other team of the same match with 403 Forbidden.
    /// </summary>
    [Fact]
    public async Task RecordMatchEventByTeam_ShouldReturnForbidden_WhenLineupBelongsToOtherTeamOfSameMatch()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(TestUserId);
        var request = CreateEvent(scenario.GuestLineupId, scenario.DefinitionId, DateTime.UtcNow.AddMinutes(-5));

        // Act
        var response = await Client.PostAsJsonAsync(
            $"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/events", new[] { request });

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        (await CountMatchEventsAsync(scenario.MatchId)).Should().Be(0);
    }

    /// <summary>
    /// Verifies that the team-scoped route cannot overwrite an existing event of the other team by reusing its ID
    /// with a lineup entry of the route team: the SQL team guard rejects it atomically (409) and the event is untouched.
    /// </summary>
    [Fact]
    public async Task RecordMatchEventByTeam_ShouldReturnConflictAndKeepOriginal_WhenEventIdBelongsToOtherTeam()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(TestUserId);
        var guestEvent = await RecordEventAsync(scenario, scenario.GuestLineupId);
        var hijack = CreateEvent(scenario.HomeLineupId, scenario.DefinitionId, DateTime.UtcNow.AddMinutes(-2)) with { Id = guestEvent.Id };

        // Act
        var response = await Client.PostAsJsonAsync(
            $"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/events", new[] { hijack });

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict, await response.Content.ReadAsStringAsync());
        (await GetEventLineupIdAsync(guestEvent.Id)).Should().Be(scenario.GuestLineupId);
        (await CountMatchEventsAsync(scenario.MatchId)).Should().Be(1);
    }

    /// <summary>
    /// Verifies that reusing the ID of another match's event to create an event in the target match is rejected
    /// and the original event is left untouched.
    /// </summary>
    [Fact]
    public async Task RecordMatchEvent_ShouldReturnConflictAndKeepOriginal_WhenEventIdBelongsToAnotherMatch()
    {
        // Arrange
        var target = await SeedOfficialMatchAsync(TestUserId);
        var foreign = await SeedOfficialMatchAsync(TestUserId);
        var foreignEvent = await RecordEventAsync(foreign, foreign.HomeLineupId);
        var hijack = CreateEvent(target.HomeLineupId, target.DefinitionId, DateTime.UtcNow.AddMinutes(-2)) with { Id = foreignEvent.Id };

        // Act
        var response = await Client.PostAsJsonAsync($"{MatchesUrl}/{target.MatchId}/events", new[] { hijack });

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.Conflict);
        (await GetEventLineupIdAsync(foreignEvent.Id)).Should().Be(foreign.HomeLineupId);
    }

    /// <summary>
    /// Verifies that an event of another match cannot be moved into the target match through the update endpoints.
    /// </summary>
    [Fact]
    public async Task UpdateMatchEvent_ShouldReturnConflictAndKeepOriginal_WhenEventBelongsToAnotherMatch()
    {
        // Arrange
        var target = await SeedOfficialMatchAsync(TestUserId);
        var foreign = await SeedOfficialMatchAsync(TestUserId);
        var foreignEvent = await RecordEventAsync(foreign, foreign.HomeLineupId);
        var request = new UpdateGameEventRequest(target.HomeLineupId, target.DefinitionId, 2, false);

        // Act
        var adminRouteResponse = await Client.PutAsJsonAsync($"{MatchesUrl}/{target.MatchId}/events/{foreignEvent.Id}", request);
        var teamRouteResponse = await Client.PutAsJsonAsync(
            $"{MatchesUrl}/{target.MatchId}/teams/{target.HomeTeamId}/events/{foreignEvent.Id}", request);

        // Assert
        adminRouteResponse.StatusCode.Should().Be(HttpStatusCode.Conflict);
        teamRouteResponse.StatusCode.Should().Be(HttpStatusCode.Conflict);
        (await GetEventLineupIdAsync(foreignEvent.Id)).Should().Be(foreign.HomeLineupId);
    }

    /// <summary>
    /// Verifies that the team-scoped update checks the team against both the event's original lineup entry
    /// and the requested lineup entry.
    /// </summary>
    [Fact]
    public async Task UpdateMatchEventByTeam_ShouldReturnForbidden_WhenEitherLineupBelongsToAnotherTeam()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(TestUserId);
        var guestEvent = await RecordEventAsync(scenario, scenario.GuestLineupId);
        var homeEvent = await RecordEventAsync(scenario, scenario.HomeLineupId);
        var homeUrl = $"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/events";

        // Act
        var originalOtherTeamResponse = await Client.PutAsJsonAsync(
            $"{homeUrl}/{guestEvent.Id}", new UpdateGameEventRequest(scenario.HomeLineupId, scenario.DefinitionId, 1, false));
        var requestedOtherTeamResponse = await Client.PutAsJsonAsync(
            $"{homeUrl}/{homeEvent.Id}", new UpdateGameEventRequest(scenario.GuestLineupId, scenario.DefinitionId, 1, false));
        var sameTeamResponse = await Client.PutAsJsonAsync(
            $"{homeUrl}/{homeEvent.Id}", new UpdateGameEventRequest(scenario.HomeBenchLineupId, scenario.DefinitionId, 2, false));

        // Assert
        originalOtherTeamResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        requestedOtherTeamResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
        sameTeamResponse.StatusCode.Should().Be(HttpStatusCode.OK, await sameTeamResponse.Content.ReadAsStringAsync());

        (await GetEventLineupIdAsync(guestEvent.Id)).Should().Be(scenario.GuestLineupId);
        (await GetEventLineupIdAsync(homeEvent.Id)).Should().Be(scenario.HomeBenchLineupId);
    }

    /// <summary>
    /// Verifies that unauthorized callers of the team-scoped update always get 403 Forbidden, before any lookup
    /// that could reveal whether the event exists.
    /// </summary>
    [Fact]
    public async Task UpdateMatchEventByTeam_ShouldReturnForbidden_BeforeLookups_WhenUserCannotManageMatch()
    {
        // Arrange
        var scenario = await SeedOfficialMatchAsync(NewUserId("official-owner"));
        var request = new UpdateGameEventRequest(scenario.HomeLineupId, scenario.DefinitionId, 1, false);

        // Act
        var missingEventResponse = await Client.PutAsJsonAsync(
            $"{MatchesUrl}/{scenario.MatchId}/teams/{scenario.HomeTeamId}/events/{Guid.NewGuid()}", request);

        // Assert
        missingEventResponse.StatusCode.Should().Be(HttpStatusCode.Forbidden);
    }

    /// <summary>
    /// Verifies that presence initialization rejects lineup entries of another match and persists nothing.
    /// </summary>
    [Fact]
    public async Task InitializePeriodPresence_ShouldReturnNotFound_WhenLineupBelongsToAnotherMatch()
    {
        // Arrange
        var target = await SeedOfficialMatchAsync(TestUserId);
        var foreign = await SeedOfficialMatchAsync(TestUserId);
        var request = new InitializePresenceRequest(1, DateTime.UtcNow.AddMinutes(-10),
        [
            new PlayerPresenceItemDto(Guid.NewGuid(), target.HomeLineupId),
            new PlayerPresenceItemDto(Guid.NewGuid(), foreign.HomeLineupId)
        ]);

        // Act
        var response = await Client.PostAsJsonAsync($"{MatchesUrl}/{target.MatchId}/presence/initialize", request);

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
        (await CountPresencesAsync(target.MatchId)).Should().Be(0);
        (await CountPresencesAsync(foreign.MatchId)).Should().Be(0);
    }

    /// <summary>
    /// Verifies that a substitution bringing in a lineup entry of another match is rejected,
    /// and one between players of different teams is rejected as a conflict.
    /// </summary>
    [Fact]
    public async Task SubstitutePlayer_ShouldRejectCrossMatchAndCrossTeamLineups()
    {
        // Arrange
        var target = await SeedOfficialMatchAsync(TestUserId);
        var foreign = await SeedOfficialMatchAsync(TestUserId);
        var timeIn = DateTime.UtcNow.AddMinutes(-10);
        var initResponse = await Client.PostAsJsonAsync($"{MatchesUrl}/{target.MatchId}/presence/initialize",
            new InitializePresenceRequest(1, timeIn, [new PlayerPresenceItemDto(Guid.NewGuid(), target.HomeLineupId)]));
        initResponse.StatusCode.Should().Be(HttpStatusCode.NoContent);

        var url = $"{MatchesUrl}/{target.MatchId}/substitutions";

        // Act
        var crossMatchResponse = await Client.PostAsJsonAsync(url,
            new SubstitutePlayerRequest(1, target.HomeLineupId, foreign.HomeBenchLineupId, Guid.NewGuid(), timeIn.AddMinutes(5)));
        var crossTeamResponse = await Client.PostAsJsonAsync(url,
            new SubstitutePlayerRequest(1, target.HomeLineupId, target.GuestLineupId, Guid.NewGuid(), timeIn.AddMinutes(5)));

        // Assert
        crossMatchResponse.StatusCode.Should().Be(HttpStatusCode.NotFound);
        crossTeamResponse.StatusCode.Should().Be(HttpStatusCode.Conflict);
        (await CountPresencesAsync(target.MatchId)).Should().Be(1);
        (await CountPresencesAsync(foreign.MatchId)).Should().Be(0);
    }

    #endregion

    #region Workflow Helpers

    /// <summary>
    /// Executes, as the current user, the sequence of match write (and match-manager analytics) requests
    /// covered by the authorization matrix, in an order that succeeds for an authorized user.
    /// </summary>
    /// <param name="scenario">The match under test.</param>
    /// <returns>The outcome of every request, in execution order.</returns>
    private async Task<IReadOnlyList<WorkflowStepResult>> ExecuteMatchWorkflowAsync(MatchScenario scenario)
    {
        var start = DateTime.UtcNow.AddMinutes(-30);
        var matchUrl = $"{MatchesUrl}/{scenario.MatchId}";
        var homeUrl = $"{matchUrl}/teams/{scenario.HomeTeamId}";

        var steps = new List<WorkflowStep>
        {
            new("catch", HttpStatusCode.OK,
                () => Client.PostAsync($"{matchUrl}/teams/{scenario.GuestTeamId}/catch", null)),
            new("anchors", HttpStatusCode.Created,
                () => Client.PostAsJsonAsync($"{matchUrl}/anchors", new[]
                {
                    new CreateTimeAnchorRequest(Guid.NewGuid(), scenario.HomeTeamId, 1, TimeAnchorType.PeriodStart, start),
                    new CreateTimeAnchorRequest(Guid.NewGuid(), scenario.HomeTeamId, 1, TimeAnchorType.PeriodEnd, start.AddMinutes(20))
                })),
            new("team-events", HttpStatusCode.Created,
                () => Client.PostAsJsonAsync($"{homeUrl}/events",
                    new[] { CreateEvent(scenario.HomeLineupId, scenario.DefinitionId, start.AddMinutes(5)) })),
            new("presence-initialize", HttpStatusCode.NoContent,
                () => Client.PostAsJsonAsync($"{matchUrl}/presence/initialize",
                    new InitializePresenceRequest(1, start, [new PlayerPresenceItemDto(Guid.NewGuid(), scenario.HomeLineupId)]))),
            new("substitution", HttpStatusCode.Created,
                () => Client.PostAsJsonAsync($"{matchUrl}/substitutions",
                    new SubstitutePlayerRequest(1, scenario.HomeLineupId, scenario.HomeBenchLineupId, Guid.NewGuid(), start.AddMinutes(10)))),
            new("sync-batch", HttpStatusCode.OK,
                () => Client.PostAsJsonAsync($"{matchUrl}/sync-batch",
                    new MatchSyncBatchRequest([CreateEvent(scenario.HomeBenchLineupId, scenario.DefinitionId, start.AddMinutes(12))], [], []))),
            new("normalize", HttpStatusCode.NoContent,
                () => Client.PutAsync($"{homeUrl}/events/normalize", null)),
            new("result", HttpStatusCode.OK,
                () => Client.PutAsJsonAsync($"{matchUrl}/result", new RecordMatchResultRequest(3, 1, null))),
            new("presence-calculate", HttpStatusCode.OK,
                () => Client.GetAsync($"{homeUrl}/presence/calculate"))
        };

        var results = new List<WorkflowStepResult>();
        foreach (var step in steps)
        {
            using var response = await step.Send();
            results.Add(new WorkflowStepResult(step.Name, step.SuccessStatus, response.StatusCode, await response.Content.ReadAsStringAsync()));
        }

        return results;
    }

    /// <summary>
    /// Executes, as the current user, the write requests against the shared JIT sandbox tournament:
    /// roster add and remove, metadata update and match scheduling.
    /// </summary>
    /// <param name="scenario">The Quick Match whose sandbox tournament is targeted.</param>
    /// <param name="freeAgentId">A player not yet rostered in the sandbox.</param>
    /// <returns>The responses, in execution order.</returns>
    private async Task<IReadOnlyList<HttpResponseMessage>> ExecuteJitSandboxWritesAsync(MatchScenario scenario, Guid freeAgentId)
    {
        return
        [
            await Client.PostAsJsonAsync($"api/tournaments/{scenario.TournamentId}/rosters/{scenario.HomeTeamId}",
                new AddPlayerToRosterRequest(freeAgentId, scenario.PositionId, 77)),
            await Client.DeleteAsync(RosterPlayerUrl(scenario, scenario.HomePlayerId)),
            await Client.PutAsJsonAsync($"{TournamentsUrl}/{scenario.TournamentId}",
                new UpdateTournamentRequest(scenario.SportId, scenario.ConfigurationId, scenario.CityId, "Hijacked Sandbox", DateTime.UtcNow.AddDays(1), null)),
            await Client.PostAsJsonAsync($"{TournamentsUrl}/{scenario.TournamentId}/matches",
                new ScheduleMatchRequest(scenario.HomeTeamId, scenario.GuestTeamId, DateTime.UtcNow.AddDays(1), "JIT-1", null))
        ];
    }

    /// <summary>
    /// Asserts that every workflow step returned its success status code.
    /// </summary>
    /// <param name="results">The workflow outcomes.</param>
    private static void AssertAllSucceeded(IReadOnlyList<WorkflowStepResult> results)
    {
        foreach (var result in results)
        {
            result.Actual.Should().Be(result.SuccessStatus, $"step '{result.Name}' should succeed (response: {result.Body})");
        }
    }

    /// <summary>
    /// Asserts that every workflow step was rejected with 403 Forbidden.
    /// </summary>
    /// <param name="results">The workflow outcomes.</param>
    private static void AssertAllForbidden(IReadOnlyList<WorkflowStepResult> results)
    {
        foreach (var result in results)
        {
            result.Actual.Should().Be(HttpStatusCode.Forbidden, $"step '{result.Name}' must be forbidden (response: {result.Body})");
        }
    }

    /// <summary>
    /// Asserts that no anchors, events or presences were written for the match and its result is still empty.
    /// </summary>
    /// <param name="matchId">The match identifier.</param>
    private async Task AssertNoMatchDataPersistedAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        var counts = await conn.QuerySingleAsync<(long Anchors, long Events, long Presences, int? HomeScore)>(@"
            SELECT
                (SELECT COUNT(*) FROM public.timeanchors WHERE matchid = @matchId),
                (SELECT COUNT(*) FROM public.gameevents ge JOIN public.matchlineups ml ON ml.id = ge.matchlineupid WHERE ml.matchid = @matchId),
                (SELECT COUNT(*) FROM public.playerpresences pp JOIN public.matchlineups ml ON ml.id = pp.matchlineupid WHERE ml.matchid = @matchId),
                (SELECT homescore FROM public.matches WHERE id = @matchId)",
            new { matchId });

        counts.Should().Be((0L, 0L, 0L, (int?)null));
    }

    /// <summary>
    /// Records a single event through the API as the current user.
    /// </summary>
    /// <param name="scenario">The match.</param>
    /// <param name="lineupId">The lineup entry of the event.</param>
    /// <returns>The recorded event request.</returns>
    private async Task<CreateGameEventRequest> RecordEventAsync(MatchScenario scenario, Guid lineupId)
    {
        var request = CreateEvent(lineupId, scenario.DefinitionId, DateTime.UtcNow.AddMinutes(-5));
        var response = await Client.PostAsJsonAsync($"{MatchesUrl}/{scenario.MatchId}/events", new[] { request });
        response.StatusCode.Should().Be(HttpStatusCode.Created, await response.Content.ReadAsStringAsync());
        return request;
    }

    /// <summary>
    /// Adds the scenario's free agent to the home roster as the current user.
    /// </summary>
    /// <param name="scenario">The scenario.</param>
    /// <returns>The HTTP response.</returns>
    private Task<HttpResponseMessage> AddFreeAgentToHomeRosterAsync(MatchScenario scenario)
        => Client.PostAsJsonAsync($"api/tournaments/{scenario.TournamentId}/rosters/{scenario.HomeTeamId}",
            new AddPlayerToRosterRequest(scenario.FreeAgentPlayerId, scenario.PositionId, 77));

    /// <summary>
    /// Builds the URL of a home roster player.
    /// </summary>
    private static string RosterPlayerUrl(MatchScenario scenario, Guid playerId)
        => $"api/tournaments/{scenario.TournamentId}/rosters/{scenario.HomeTeamId}/{playerId}";

    /// <summary>
    /// Creates a valid single event request.
    /// </summary>
    private static CreateGameEventRequest CreateEvent(Guid lineupId, Guid definitionId, DateTime timestamp)
        => new(Guid.NewGuid(), lineupId, definitionId, 1, timestamp, false);

    /// <summary>
    /// Creates a unique Auth0-like user identifier.
    /// </summary>
    private static string NewUserId(string prefix) => $"auth0|{prefix}-{Guid.NewGuid():N}";

    #endregion

    #region Seed Helpers

    /// <summary>
    /// Seeds an official (non-JIT) tournament owned by <paramref name="ownerId"/> with a match between two rostered teams,
    /// two home lineup entries, one guest lineup entry, an event definition and an unrostered free agent.
    /// </summary>
    /// <param name="ownerId">The tournament owner.</param>
    /// <returns>The seeded scenario.</returns>
    private async Task<MatchScenario> SeedOfficialMatchAsync(string ownerId)
    {
        var suffix = Guid.NewGuid().ToString("N")[..8];
        var sportId = Guid.NewGuid();
        var configId = Guid.NewGuid();
        await SeedSportWithConfigAsync(sportId, $"AuthSport_{suffix}", $"A{suffix[..6]}", configId);

        await using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var tx = await conn.BeginTransactionAsync();

        var cityId = await SeedCityAsync(conn, tx);
        await conn.ExecuteAsync(
            "INSERT INTO public.users (id, email, displayname, createdat) VALUES (@ownerId, @email, 'Official Owner', NOW()) ON CONFLICT (id) DO NOTHING",
            new { ownerId, email = $"{suffix}@official.test" }, tx);

        var clubId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.clubs (id, cityid, name, createdat) VALUES (@clubId, @cityId, @name, NOW())",
            new { clubId, cityId, name = $"Club {suffix}" }, tx);

        var tournamentId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.tournaments (id, sportid, configurationid, cityid, ownerid, name, isjit, startdate, createdat)
            VALUES (@tournamentId, @sportId, @configId, @cityId, @ownerId, @name, FALSE, NOW() - INTERVAL '1 day', NOW())",
            new { tournamentId, sportId, configId, cityId, ownerId, name = $"Official {suffix}" }, tx);

        var positionId = Guid.NewGuid();
        await conn.ExecuteAsync("INSERT INTO public.playerpositiondefinitions (id, sportid, name, shortname) VALUES (@positionId, @sportId, 'Utility', 'UTL')",
            new { positionId, sportId }, tx);

        var homeTeamId = await SeedTeamAsync(conn, tx, clubId, sportId, $"Home {suffix}");
        var guestTeamId = await SeedTeamAsync(conn, tx, clubId, sportId, $"Guest {suffix}");

        var matchId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.matches (id, tournamentid, hometeamid, guestteamid, scheduledat, matchnumber, createdat)
            VALUES (@matchId, @tournamentId, @homeTeamId, @guestTeamId, NOW(), @number, NOW())",
            new { matchId, tournamentId, homeTeamId, guestTeamId, number = $"AUTH-{suffix}" }, tx);

        var lineupContext = new LineupSeedContext(conn, tx, clubId, tournamentId, matchId, positionId);
        var (homePlayerId, homeLineupId) = await SeedLineupPlayerAsync(lineupContext, homeTeamId, 1);
        var (_, homeBenchLineupId) = await SeedLineupPlayerAsync(lineupContext, homeTeamId, 2);
        var (_, guestLineupId) = await SeedLineupPlayerAsync(lineupContext, guestTeamId, 1);

        var definitionId = await SeedEventDefinitionAsync(conn, tx, sportId);
        var freeAgentPlayerId = await SeedPlayerAsync(conn, tx, clubId);

        await tx.CommitAsync();

        return new MatchScenario(
            sportId, configId, cityId, clubId, tournamentId, ownerId, matchId, homeTeamId, guestTeamId,
            homePlayerId, homeLineupId, homeBenchLineupId, guestLineupId, positionId, definitionId, freeAgentPlayerId);
    }

    /// <summary>
    /// Creates a Quick Match through <c>POST /api/Matches/quick</c> as <paramref name="creatorId"/>
    /// (seeding the sandbox first when no sport is given) and resolves its lineup entries.
    /// </summary>
    /// <param name="creatorId">The Quick Start user creating the match.</param>
    /// <param name="sportId">An existing sport with a seeded sandbox, or <c>null</c> to seed a new one.</param>
    /// <param name="configurationId">The configuration of <paramref name="sportId"/>.</param>
    /// <returns>The Quick Match scenario.</returns>
    private async Task<MatchScenario> CreateQuickMatchAsync(string creatorId, Guid? sportId = null, Guid? configurationId = null)
    {
        var sandboxSportId = sportId ?? Guid.NewGuid();
        var sandboxConfigId = configurationId ?? Guid.NewGuid();
        if (sportId is null)
        {
            var suffix = Guid.NewGuid().ToString("N")[..8];
            await SeedSportWithConfigAsync(sandboxSportId, $"QuickSport_{suffix}", $"Q{suffix[..6]}", sandboxConfigId);
            await SeedQuickMatchSandboxAsync(sandboxSportId, sandboxConfigId, rosterSize: 3);
        }

        var matchId = Guid.NewGuid();
        var response = await ExecuteAsUserAsync(
            creatorId,
            () => Client.PostAsJsonAsync($"{MatchesUrl}/quick", new CreateQuickMatchRequest(matchId, sandboxSportId, sandboxConfigId, false)));
        response.StatusCode.Should().Be(HttpStatusCode.Created, await response.Content.ReadAsStringAsync());

        return await LoadQuickMatchScenarioAsync(matchId, sandboxSportId, sandboxConfigId);
    }

    /// <summary>
    /// Loads the identifiers of a created Quick Match, its sandbox, lineups, and seeds an event definition and a free agent.
    /// </summary>
    private async Task<MatchScenario> LoadQuickMatchScenarioAsync(Guid matchId, Guid sportId, Guid configId)
    {
        await using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();

        var match = await conn.QuerySingleAsync<(Guid TournamentId, Guid HomeTeamId, Guid GuestTeamId, string OwnerId, Guid CityId)>(@"
            SELECT m.tournamentid, m.hometeamid, m.guestteamid, t.ownerid, t.cityid
            FROM public.matches m JOIN public.tournaments t ON t.id = m.tournamentid
            WHERE m.id = @matchId", new { matchId });

        var lineups = (await conn.QueryAsync<(Guid LineupId, Guid TeamId, Guid PlayerId, Guid ClubId, Guid PositionId)>(@"
            SELECT ml.id, pr.teamid, pr.playerid, p.homeclubid, ml.positionid
            FROM public.matchlineups ml
            JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
            JOIN public.players p ON p.id = pr.playerid
            WHERE ml.matchid = @matchId
            ORDER BY ml.number", new { matchId })).ToList();

        var home = lineups.Where(l => l.TeamId == match.HomeTeamId).ToList();
        var guest = lineups.First(l => l.TeamId == match.GuestTeamId);

        await using var tx = await conn.BeginTransactionAsync();
        var definitionId = await SeedEventDefinitionAsync(conn, tx, sportId);
        var freeAgentPlayerId = await SeedPlayerAsync(conn, tx, home[0].ClubId);
        await tx.CommitAsync();

        return new MatchScenario(
            sportId, configId, match.CityId, home[0].ClubId, match.TournamentId, match.OwnerId, matchId, match.HomeTeamId, match.GuestTeamId,
            home[0].PlayerId, home[0].LineupId, home[1].LineupId, guest.LineupId, home[0].PositionId, definitionId, freeAgentPlayerId);
    }

    /// <summary>
    /// Seeds a user with a unique e-mail address.
    /// </summary>
    /// <param name="prefix">The user identifier prefix.</param>
    /// <returns>The user identifier and e-mail address.</returns>
    private async Task<(string UserId, string Email)> SeedUserAsync(string prefix)
    {
        var userId = NewUserId(prefix);
        var email = $"{Guid.NewGuid():N}@{prefix}.test";
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync(
            "INSERT INTO public.users (id, email, displayname, createdat) VALUES (@userId, @email, 'Seeded User', NOW())",
            new { userId, email });
        return (userId, email);
    }

    /// <summary>
    /// Seeds a player of the club that is not rostered anywhere.
    /// </summary>
    private async Task<Guid> SeedFreeAgentAsync(Guid clubId)
    {
        await using var conn = (DbConnection)Fixture.ConnectionFactory.CreateConnection();
        await conn.OpenAsync();
        await using var tx = await conn.BeginTransactionAsync();
        var playerId = await SeedPlayerAsync(conn, tx, clubId);
        await tx.CommitAsync();
        return playerId;
    }

    /// <summary>
    /// Removes the recorded creator of a match (simulates legacy Quick Matches created before the column existed).
    /// </summary>
    private async Task ClearCreatedByUserIdAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        await conn.ExecuteAsync("UPDATE public.matches SET createdbyuserid = NULL WHERE id = @matchId", new { matchId });
    }

    /// <summary>
    /// Reads the recorded creator of a match.
    /// </summary>
    private async Task<string?> GetCreatedByUserIdAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<string?>("SELECT createdbyuserid FROM public.matches WHERE id = @matchId", new { matchId });
    }

    /// <summary>
    /// Reads the lineup entry currently referenced by a game event.
    /// </summary>
    private async Task<Guid> GetEventLineupIdAsync(Guid eventId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.QuerySingleAsync<Guid>("SELECT matchlineupid FROM public.gameevents WHERE id = @eventId", new { eventId });
    }

    /// <summary>
    /// Counts the game events of a match.
    /// </summary>
    private async Task<long> CountMatchEventsAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.ExecuteScalarAsync<long>(
            "SELECT COUNT(*) FROM public.gameevents ge JOIN public.matchlineups ml ON ml.id = ge.matchlineupid WHERE ml.matchid = @matchId",
            new { matchId });
    }

    /// <summary>
    /// Counts the player presences of a match.
    /// </summary>
    private async Task<long> CountPresencesAsync(Guid matchId)
    {
        using var conn = Fixture.ConnectionFactory.CreateConnection();
        return await conn.ExecuteScalarAsync<long>(
            "SELECT COUNT(*) FROM public.playerpresences pp JOIN public.matchlineups ml ON ml.id = pp.matchlineupid WHERE ml.matchid = @matchId",
            new { matchId });
    }

    /// <summary>
    /// Ensures the shared test geography exists and returns the city identifier.
    /// </summary>
    private static async Task<Guid> SeedCityAsync(DbConnection conn, DbTransaction tx)
    {
        var cityId = Guid.Parse("c0000000-0000-0000-0000-000000000005");
        await conn.ExecuteAsync(@"
            INSERT INTO public.countries (name, code) VALUES ('country', 'CTR') ON CONFLICT DO NOTHING;
            INSERT INTO public.regions (countryid, name)
                SELECT id, 'region' FROM public.countries WHERE code = 'CTR' ON CONFLICT DO NOTHING;
            INSERT INTO public.cities (id, regionid, name)
                SELECT @cityId, id, 'city' FROM public.regions WHERE name = 'region' ON CONFLICT DO NOTHING;",
            new { cityId }, tx);
        return cityId;
    }

    /// <summary>
    /// Seeds a team of the club.
    /// </summary>
    private static async Task<Guid> SeedTeamAsync(DbConnection conn, DbTransaction tx, Guid clubId, Guid sportId, string name)
    {
        var teamId = Guid.NewGuid();
        await conn.ExecuteAsync(
            "INSERT INTO public.teams (id, clubid, sportid, name, gender, createdat) VALUES (@teamId, @clubId, @sportId, @name, 0, NOW())",
            new { teamId, clubId, sportId, name }, tx);
        return teamId;
    }

    /// <summary>
    /// Seeds a player of the club.
    /// </summary>
    private static async Task<Guid> SeedPlayerAsync(DbConnection conn, DbTransaction tx, Guid clubId)
    {
        var playerId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.players (id, homeclubid, firstname, lastname, birthdate, gender, createdat)
            VALUES (@playerId, @clubId, 'Auth', 'Player', '2000-01-01', 0, NOW())",
            new { playerId, clubId }, tx);
        return playerId;
    }

    /// <summary>
    /// Seeds a player rostered for the team in the tournament and listed in the match lineup.
    /// </summary>
    private static async Task<(Guid PlayerId, Guid LineupId)> SeedLineupPlayerAsync(LineupSeedContext context, Guid teamId, int number)
    {
        var playerId = await SeedPlayerAsync(context.Connection, context.Transaction, context.ClubId);
        var rosterId = Guid.NewGuid();
        var lineupId = Guid.NewGuid();

        await context.Connection.ExecuteAsync(@"
            INSERT INTO public.playerrosters (id, playerid, tournamentid, teamid, number, positionid, createdat)
            VALUES (@rosterId, @playerId, @tournamentId, @teamId, @number, @positionId, NOW());

            INSERT INTO public.matchlineups (id, matchid, playerrosterid, number, positionid)
            VALUES (@lineupId, @matchId, @rosterId, @number, @positionId);",
            new
            {
                rosterId,
                playerId,
                tournamentId = context.TournamentId,
                teamId,
                number,
                positionId = context.PositionId,
                lineupId,
                matchId = context.MatchId
            },
            context.Transaction);

        return (playerId, lineupId);
    }

    /// <summary>
    /// Seeds a non-shot event definition with a unique name for the sport.
    /// </summary>
    private static async Task<Guid> SeedEventDefinitionAsync(DbConnection conn, DbTransaction tx, Guid sportId)
    {
        var definitionId = Guid.NewGuid();
        await conn.ExecuteAsync(@"
            INSERT INTO public.eventdefinitions (id, sportid, name, shortname, ispositive, isshot, score, createdat)
            VALUES (@definitionId, @sportId, @name, 'ST', TRUE, FALSE, 0, NOW())",
            new { definitionId, sportId, name = $"Steal {definitionId:N}" }, tx);
        return definitionId;
    }

    #endregion

    #region Records

    /// <summary>
    /// Identifiers of a seeded match and its surroundings.
    /// </summary>
    private sealed record MatchScenario(
        Guid SportId,
        Guid ConfigurationId,
        Guid CityId,
        Guid ClubId,
        Guid TournamentId,
        string TournamentOwnerId,
        Guid MatchId,
        Guid HomeTeamId,
        Guid GuestTeamId,
        Guid HomePlayerId,
        Guid HomeLineupId,
        Guid HomeBenchLineupId,
        Guid GuestLineupId,
        Guid PositionId,
        Guid DefinitionId,
        Guid FreeAgentPlayerId);

    /// <summary>
    /// The shared state needed to seed lineup players within one transaction.
    /// </summary>
    private sealed record LineupSeedContext(
        DbConnection Connection,
        DbTransaction Transaction,
        Guid ClubId,
        Guid TournamentId,
        Guid MatchId,
        Guid PositionId);

    /// <summary>
    /// A named request of the match workflow and the status code it returns when authorized.
    /// </summary>
    private sealed record WorkflowStep(string Name, HttpStatusCode SuccessStatus, Func<Task<HttpResponseMessage>> Send);

    /// <summary>
    /// The outcome of a workflow step.
    /// </summary>
    private sealed record WorkflowStepResult(string Name, HttpStatusCode SuccessStatus, HttpStatusCode Actual, string Body);

    #endregion
}
