using FluentAssertions;
using MediatR;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Clubs.DTOs;
using TTA.BusinessLogic.Features.Clubs.Queries;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for the catalog read actions of <see cref="ClubsController"/>.
/// </summary>
public class ClubsControllerCatalogTests
{
    private readonly Mock<IMediator> _mediatorMock = new();
    private readonly ClubsController _controller;

    public ClubsControllerCatalogTests()
    {
        _controller = new ClubsController(
            _mediatorMock.Object,
            Mock.Of<ILogger<ClubsController>>(),
            new Auth0Settings("https://test.auth0.com/", "test-client", "test-api", "https://tta-api.com/"));
    }

    /// <summary>
    /// Verifies that the club catalog query is dispatched with the token and HTTP 200 is returned.
    /// </summary>
    [Fact]
    public async Task GetAll_ShouldDispatchQueryWithToken_AndReturnOk()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        IEnumerable<ClubResponse> clubs = [];
        _mediatorMock
            .Setup(m => m.Send(It.IsAny<GetClubsQuery>(), cts.Token))
            .ReturnsAsync(clubs);

        // Act
        var result = await _controller.GetAll(cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(clubs);
        _mediatorMock.Verify(m => m.Send(It.IsAny<GetClubsQuery>(), cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that the club teams query is dispatched with the token and HTTP 200 is returned.
    /// </summary>
    [Fact]
    public async Task GetTeams_ShouldDispatchQueryWithToken_AndReturnOk()
    {
        // Arrange
        var clubId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        IEnumerable<TeamResponse> teams = [];
        _mediatorMock
            .Setup(m => m.Send(new GetTeamsByClubQuery(clubId), cts.Token))
            .ReturnsAsync(teams);

        // Act
        var result = await _controller.GetTeams(clubId, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(teams);
        _mediatorMock.Verify(m => m.Send(new GetTeamsByClubQuery(clubId), cts.Token), Times.Once);
    }
}
