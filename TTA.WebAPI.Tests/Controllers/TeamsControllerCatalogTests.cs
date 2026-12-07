using FluentAssertions;
using MediatR;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for the catalog read action of <see cref="TeamsController"/>.
/// </summary>
public class TeamsControllerCatalogTests
{
    private readonly Mock<IMediator> _mediatorMock = new();
    private readonly TeamsController _controller;

    public TeamsControllerCatalogTests()
    {
        _controller = new TeamsController(_mediatorMock.Object, Mock.Of<ILogger<TeamsController>>());
    }

    /// <summary>
    /// Verifies that the sport filter and the cancellation token are dispatched and HTTP 200 is returned.
    /// </summary>
    [Fact]
    public async Task GetAll_ShouldDispatchQueryWithSportAndToken_AndReturnOk()
    {
        // Arrange
        var sportId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        IEnumerable<TeamResponse> teams = [];
        _mediatorMock
            .Setup(m => m.Send(new GetTeamsQuery(sportId), cts.Token))
            .ReturnsAsync(teams);

        // Act
        var result = await _controller.GetAll(sportId, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(teams);
        _mediatorMock.Verify(m => m.Send(new GetTeamsQuery(sportId), cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that no sport filter is sent when the query parameter is omitted.
    /// </summary>
    [Fact]
    public async Task GetAll_ShouldDispatchQueryWithoutSportFilter_WhenSportIsNull()
    {
        // Arrange
        _mediatorMock
            .Setup(m => m.Send(It.IsAny<GetTeamsQuery>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync([]);

        // Act
        await _controller.GetAll(null, CancellationToken.None);

        // Assert
        _mediatorMock.Verify(m => m.Send(new GetTeamsQuery(null), It.IsAny<CancellationToken>()), Times.Once);
    }
}
