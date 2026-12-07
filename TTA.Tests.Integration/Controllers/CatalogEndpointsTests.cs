using Dapper;
using FluentAssertions;
using System.Net;
using System.Net.Http.Json;
using TTA.BusinessLogic.Features.Clubs.DTOs;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.Tests.Integration.Infrastructure;
using Xunit.Abstractions;

namespace TTA.Tests.Integration.Controllers;

/// <summary>
/// End-to-end tests for the anonymous catalog endpoints of the tournaments, clubs and teams controllers,
/// running against the seeded <c>03</c> + <c>04</c> Super League 2026/27 R2 Group B data.
/// </summary>
public class CatalogEndpointsTests(DatabaseFixture fixture, ITestOutputHelper output)
    : BaseApiTest(fixture, output)
{
    private static readonly Guid WaterpoloSportId = Guid.Parse("6f2e8f1a-7b3c-4d5e-8f9a-0b1c2d3e4f5f");
    private static readonly Guid SuperLeagueTournamentId = Guid.Parse("33333333-3333-3333-0238-000000000001");
    private static readonly Guid TrainingClubId = Guid.Parse("11111111-1111-1111-1111-000000000001");
    private static readonly Guid MariupolClubId = Guid.Parse("11111111-1111-1111-0238-000000000001");

    /// <summary>
    /// Verifies that the tournament catalog hides JIT tournaments by default.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldReturnOnlyNonJitTournaments_ByDefault()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var response = await Client.GetAsync("/api/tournaments");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<List<TournamentResponse>>(JsonOptions);
        result.Should().ContainSingle().Which.Id.Should().Be(SuperLeagueTournamentId);
    }

    /// <summary>
    /// Verifies that <c>includeJit=true</c> and the sport filter are honoured by the tournament catalog.
    /// </summary>
    [Fact]
    public async Task GetTournaments_ShouldIncludeJitTournaments_WhenRequested()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var withJit = await Client.GetFromJsonAsync<List<TournamentResponse>>(
            $"/api/tournaments?sportId={WaterpoloSportId}&includeJit=true", JsonOptions);
        var otherSport = await Client.GetFromJsonAsync<List<TournamentResponse>>(
            $"/api/tournaments?sportId={Guid.NewGuid()}&includeJit=true", JsonOptions);

        // Assert
        withJit.Should().HaveCount(3);
        otherSport.Should().BeEmpty();
    }

    /// <summary>
    /// Verifies that the tournament teams endpoint returns the three Group B teams.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnGroupBTeams_WhenTournamentExists()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var response = await Client.GetAsync($"/api/tournaments/{SuperLeagueTournamentId}/teams");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<List<TeamResponse>>(JsonOptions);
        result.Should().HaveCount(3).And.OnlyContain(t => t.SportId == WaterpoloSportId);
    }

    /// <summary>
    /// Verifies that the tournament teams endpoint returns 404 for an unknown tournament.
    /// </summary>
    [Fact]
    public async Task GetTournamentTeams_ShouldReturnNotFound_WhenTournamentDoesNotExist()
    {
        // Act
        var response = await Client.GetAsync($"/api/tournaments/{Guid.NewGuid()}/teams");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    /// <summary>
    /// Verifies that the club catalog returns every seeded club.
    /// </summary>
    [Fact]
    public async Task GetClubs_ShouldReturnAllSeededClubs()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var response = await Client.GetAsync("/api/clubs");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<List<ClubResponse>>(JsonOptions);
        result.Should().HaveCount(7);
        result.Should().Contain(c => c.Id == TrainingClubId && c.Name == "TTA Training Club");
    }

    /// <summary>
    /// Verifies that the club teams endpoint returns the teams of a seeded club.
    /// </summary>
    [Fact]
    public async Task GetClubTeams_ShouldReturnClubTeams_WhenClubExists()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var response = await Client.GetAsync($"/api/clubs/{MariupolClubId}/teams");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.OK);
        var result = await response.Content.ReadFromJsonAsync<List<TeamResponse>>(JsonOptions);
        result.Should().ContainSingle().Which.ClubId.Should().Be(MariupolClubId);
    }

    /// <summary>
    /// Verifies that the club teams endpoint returns 404 for an unknown club.
    /// </summary>
    [Fact]
    public async Task GetClubTeams_ShouldReturnNotFound_WhenClubDoesNotExist()
    {
        // Act
        var response = await Client.GetAsync($"/api/clubs/{Guid.NewGuid()}/teams");

        // Assert
        response.StatusCode.Should().Be(HttpStatusCode.NotFound);
    }

    /// <summary>
    /// Verifies that the team catalog returns all teams, and honours the sport filter.
    /// </summary>
    [Fact]
    public async Task GetTeams_ShouldReturnTeams_AndHonourSportFilter()
    {
        // Arrange
        await ApplySuperleagueSeedsAsync();

        // Act
        var all = await Client.GetFromJsonAsync<List<TeamResponse>>("/api/teams", JsonOptions);
        var waterpolo = await Client.GetFromJsonAsync<List<TeamResponse>>($"/api/teams?sportId={WaterpoloSportId}", JsonOptions);
        var unknown = await Client.GetFromJsonAsync<List<TeamResponse>>($"/api/teams?sportId={Guid.NewGuid()}", JsonOptions);

        // Assert
        all.Should().HaveCount(8);
        waterpolo.Should().HaveCount(8);
        unknown.Should().BeEmpty();
    }
}
