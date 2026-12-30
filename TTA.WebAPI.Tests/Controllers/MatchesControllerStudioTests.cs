using FluentAssertions;
using FluentValidation;
using FluentValidation.Results;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using Moq;
using System.Reflection;
using TTA.BusinessLogic.Features.Matches.Commands;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for <see cref="MatchesController.GetMatchStudioSnapshot"/> and <see cref="MatchesController.PublishMatchStudio"/>.
/// </summary>
public class MatchesControllerStudioTests
{
    private readonly Mock<IMediator> _mediatorMock = new();
    private readonly Mock<IValidator<GetMatchStudioSnapshotQuery>> _queryValidatorMock = new();
    private readonly Mock<IValidator<PublishMatchStudioRequest>> _requestValidatorMock = new();
    private readonly MatchesController _controller;

    public MatchesControllerStudioTests()
    {
        _controller = new MatchesController(
            _mediatorMock.Object,
            Mock.Of<IMatchAccessService>(),
            Mock.Of<ILogger<MatchesController>>(),
            new Auth0Settings("https://test.auth0.com/", "test-client", "test-api", "https://tta-api.com/"));
    }

    /// <summary>
    /// Verifies that a valid snapshot request dispatches the query with the cancellation token and returns HTTP 200 with the snapshot.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldReturnOk_WhenQueryIsValid()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var query = new GetMatchStudioSnapshotQuery(Guid.NewGuid());
        var snapshot = BuildSnapshot();
        _queryValidatorMock.Setup(v => v.ValidateAsync(query, cts.Token)).ReturnsAsync(new ValidationResult());
        _mediatorMock.Setup(m => m.Send(query, cts.Token)).ReturnsAsync(snapshot);

        // Act
        var result = await _controller.GetMatchStudioSnapshot(query.MatchId, _queryValidatorMock.Object, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(snapshot);
        _mediatorMock.Verify(m => m.Send(query, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that an invalid snapshot request returns HTTP 400 and never reaches the mediator.
    /// </summary>
    [Fact]
    public async Task GetMatchStudioSnapshot_ShouldReturnBadRequest_WhenValidationFails()
    {
        // Arrange
        _queryValidatorMock
            .Setup(v => v.ValidateAsync(It.IsAny<GetMatchStudioSnapshotQuery>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ValidationResult([new ValidationFailure("MatchId", "Match ID is required.")]));

        // Act
        var result = await _controller.GetMatchStudioSnapshot(Guid.Empty, _queryValidatorMock.Object, CancellationToken.None);

        // Assert
        result.Should().BeOfType<BadRequestObjectResult>()
            .Which.Value.Should().BeAssignableTo<IDictionary<string, string[]>>()
            .Which.Should().ContainKey("MatchId");
        _mediatorMock.VerifyNoOtherCalls();
    }

    /// <summary>
    /// Verifies that a valid publish request dispatches the command with the route match, the payload and the cancellation token.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldReturnOk_WhenRequestIsValid()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var matchId = Guid.NewGuid();
        var request = BuildRequest();
        var command = new PublishMatchStudioCommand(matchId, request);
        var response = new PublishMatchStudioResponse(matchId, request.TeamIds, request.TeamIds, [], [], [], 5, 4, null);
        _requestValidatorMock.Setup(v => v.ValidateAsync(request, cts.Token)).ReturnsAsync(new ValidationResult());
        _mediatorMock.Setup(m => m.Send(command, cts.Token)).ReturnsAsync(response);

        // Act
        var result = await _controller.PublishMatchStudio(matchId, request, _requestValidatorMock.Object, cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(response);
        _mediatorMock.Verify(m => m.Send(command, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that an invalid publish request returns validation problem details and never reaches the mediator.
    /// </summary>
    [Fact]
    public async Task PublishMatchStudio_ShouldReturnValidationProblem_WhenValidationFails()
    {
        // Arrange
        _requestValidatorMock
            .Setup(v => v.ValidateAsync(It.IsAny<PublishMatchStudioRequest>(), It.IsAny<CancellationToken>()))
            .ReturnsAsync(new ValidationResult([new ValidationFailure("TeamIds", "Team IDs must be unique.")]));

        // Act
        var result = await _controller.PublishMatchStudio(
            Guid.NewGuid(), BuildRequest(), _requestValidatorMock.Object, CancellationToken.None);

        // Assert
        result.Should().BeAssignableTo<ObjectResult>()
            .Which.Value.Should().BeOfType<ValidationProblemDetails>()
            .Which.Errors.Should().ContainKey("TeamIds");
        _mediatorMock.VerifyNoOtherCalls();
    }

    /// <summary>
    /// Verifies that each studio action is protected by its own policy.
    /// </summary>
    /// <param name="actionName">The controller action.</param>
    /// <param name="expectedPolicy">The policy that must protect it.</param>
    [Theory]
    [InlineData(nameof(MatchesController.GetMatchStudioSnapshot), AuthorizationPolicies.StudioSnapshot)]
    [InlineData(nameof(MatchesController.PublishMatchStudio), AuthorizationPolicies.GlobalAdmin)]
    [InlineData(nameof(MatchesController.GetMatchAnalysisSnapshot), InternalApiKeyConstants.PolicyName)]
    public void StudioActions_ShouldRequireExpectedPolicy(string actionName, string expectedPolicy)
    {
        // Act
        var attribute = typeof(MatchesController).GetMethod(actionName)!.GetCustomAttribute<AuthorizeAttribute>();

        // Assert
        attribute!.Policy.Should().Be(expectedPolicy);
        attribute.AuthenticationSchemes.Should().BeNull();
    }

    private static PublishMatchStudioRequest BuildRequest() => new([Guid.NewGuid(), Guid.NewGuid()], [], [], [], 5, 4);

    private static MatchStudioSnapshotResponse BuildSnapshot()
    {
        var team = new MatchAnalysisTeamResponse(Guid.NewGuid(), "Team");
        return new MatchStudioSnapshotResponse(
            new MatchAnalysisMatchResponse(Guid.NewGuid(), Guid.NewGuid(), "Cup", DateTime.UtcNow, null, null, null, null, null),
            new MatchStudioTeamsResponse(team, team),
            new MatchAnalysisSportResponse(Guid.NewGuid(), "Water Polo", "WP"),
            new MatchAnalysisSportConfigurationResponse(Guid.NewGuid(), true, 4, 8, "25x20", 15, 15, 7, 25m, 20m, 3, "<svg/>", null),
            [],
            [],
            [],
            []);
    }
}