using FluentAssertions;
using MediatR;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for the catalog read actions of <see cref="TournamentsController"/>.
/// </summary>
public class TournamentsControllerTests
{
    private readonly Mock<IMediator> _mediatorMock = new();
    private readonly TournamentsController _controller;

    public TournamentsControllerTests()
    {
        _controller = new TournamentsController(
            _mediatorMock.Object,
            Mock.Of<IMatchAccessService>(),
            Mock.Of<ILogger<TournamentsController>>(),
            new Auth0Settings("https://test.auth0.com/", "test-client", "test-api", "https://tta-api.com/"));
    }

    /// <summary>
    /// Verifies that the filters and the cancellation token are dispatched and HTTP 200 is returned.
    /// </summary>
    [Fact]
    public async Task GetAll_ShouldDispatchQueryWithFiltersAndToken_AndReturnOk()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        IEnumerable<TournamentResponse> tournaments = [];
        _mediatorMock
            .Setup(m => m.Send(new GetTournamentsQuery(sportId, true), cts.Token))
            .ReturnsAsync(tournaments);

        // Act
        var result = await _controller.GetAll(sportId, true, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(tournaments);
        _mediatorMock.Verify(m => m.Send(new GetTournamentsQuery(sportId, true), cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that JIT tournaments are excluded and no sport filter is applied by default.
    /// </summary>
    [Fact]
    public async Task GetAll_ShouldExcludeJitByDefault()
    {
        // Arrange
        _mediatorMock
            .Setup(m => m.Send(It.IsAny<GetTournamentsQuery>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        await _controller.GetAll(null);

        // Assert
        _mediatorMock.Verify(
            m => m.Send(new GetTournamentsQuery(null, false), It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that the tournament teams query is dispatched with the token and HTTP 200 is returned.
    /// </summary>
    [Fact]
    public async Task GetTeams_ShouldDispatchQueryWithToken_AndReturnOk()
    {
        // Arrange
        var tournamentId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        IEnumerable<TeamResponse> teams = [];
        _mediatorMock
            .Setup(m => m.Send(new GetTournamentTeamsQuery(tournamentId), cts.Token))
            .ReturnsAsync(teams);

        // Act
        var result = await _controller.GetTeams(tournamentId, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(teams);
        _mediatorMock.Verify(m => m.Send(new GetTournamentTeamsQuery(tournamentId), cts.Token), Times.Once);
    }
}
