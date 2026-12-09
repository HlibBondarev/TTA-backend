using FluentAssertions;
using FluentValidation;
using FluentValidation.Results;
using MediatR;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using System.Security.Claims;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Commands;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for the catalog read actions and the update action of <see cref="TournamentsController"/>.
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

    /// <summary>
    /// Verifies that the update action propagates the request cancellation token to both the validator and the mediator,
    /// dispatches the command for the current user and returns HTTP 200.
    /// </summary>
    [Fact]
    public async Task Update_ShouldPropagateCancellationTokenToValidatorAndMediator_AndReturnOk()
    {
        // Arrange
        const string userId = "auth0|tournament-owner";
        var tournamentId = Guid.NewGuid();
        using var cts = new CancellationTokenSource();
        var request = new UpdateTournamentRequest(
            Guid.NewGuid(), Guid.NewGuid(), Guid.NewGuid(), "Updated Cup", DateTime.UtcNow.AddDays(1), null);
        var response = new TournamentResponse(
            Id: tournamentId,
            Name: request.Name,
            SportId: request.SportId,
            ConfigurationId: request.ConfigurationId,
            CityId: request.CityId,
            OwnerId: userId,
            StartDate: request.StartDate,
            EndDate: request.EndDate,
            CreatedAt: DateTime.UtcNow);

        var validatorMock = new Mock<IValidator<UpdateTournamentRequest>>();
        validatorMock
            .Setup(v => v.ValidateAsync(request, cts.Token))
            .ReturnsAsync(new ValidationResult());

        _mediatorMock
            .Setup(m => m.Send(It.IsAny<UpdateTournamentCommand>(), cts.Token))
            .ReturnsAsync(response);

        SetCurrentUser(userId);

        // Act
        var result = await _controller.Update(tournamentId, request, validatorMock.Object, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(response);
        validatorMock.Verify(v => v.ValidateAsync(request, cts.Token), Times.Once);
        _mediatorMock.Verify(
            m => m.Send(It.Is<UpdateTournamentCommand>(c => c.Id == tournamentId && c.OwnerId == userId), cts.Token),
            Times.Once);
    }

    /// <summary>
    /// Assigns an authenticated user with the given subject identifier to the controller under test.
    /// </summary>
    /// <param name="userId">The subject identifier of the current user.</param>
    private void SetCurrentUser(string userId)
        => _controller.ControllerContext = new ControllerContext
        {
            HttpContext = new DefaultHttpContext
            {
                User = new ClaimsPrincipal(new ClaimsIdentity([new Claim(ClaimTypes.NameIdentifier, userId)], "Test"))
            }
        };
}
