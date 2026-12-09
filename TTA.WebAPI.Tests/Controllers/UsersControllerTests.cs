using FluentAssertions;
using MediatR;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc;
using Microsoft.Extensions.Logging;
using Moq;
using System.Security.Authentication;
using System.Security.Claims;
using TTA.BusinessLogic.Features.Users.DTOs;
using TTA.BusinessLogic.Features.Users.Queries;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Controllers;

namespace TTA.WebAPI.Tests.Controllers;

/// <summary>
/// Unit tests for <see cref="UsersController"/>.
/// </summary>
public class UsersControllerTests
{
    private const string ClaimsNamespace = "https://tta-api.com/";
    private const string UserId = "auth0|current-user";
    private const string Email = "current@example.com";
    private const string DisplayName = "Current User";

    private readonly Mock<IMediator> _mediatorMock = new();
    private readonly UsersController _controller;

    public UsersControllerTests()
    {
        _controller = new UsersController(
            _mediatorMock.Object,
            Mock.Of<ILogger<UsersController>>(),
            new Auth0Settings("https://test.auth0.com/", "test-client", "test-api", ClaimsNamespace));
    }

    /// <summary>
    /// Verifies that the query is dispatched with the values extracted from the claims and the cancellation token,
    /// and that HTTP 200 is returned with the handler result.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldDispatchQueryWithClaimsAndToken_AndReturnOk()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        SetCurrentUser(
            new Claim(ClaimTypes.NameIdentifier, UserId),
            new Claim($"{ClaimsNamespace}email", Email),
            new Claim($"{ClaimsNamespace}display_name", DisplayName));

        var expectedQuery = new GetCurrentUserQuery(UserId, Email, DisplayName);
        var response = new CurrentUserResponse(UserId, Email, DisplayName, true);
        _mediatorMock.Setup(m => m.Send(expectedQuery, cts.Token)).ReturnsAsync(response);

        // Act
        var result = await _controller.GetMe(cts.Token);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(response);
        _mediatorMock.Verify(m => m.Send(expectedQuery, cts.Token), Times.Once);
    }

    /// <summary>
    /// Verifies that empty fallback values are dispatched when the email and display name claims are absent.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldDispatchEmptyFallbackValues_WhenEmailAndNameClaimsAreMissing()
    {
        // Arrange
        SetCurrentUser(new Claim(ClaimTypes.NameIdentifier, UserId));

        var expectedQuery = new GetCurrentUserQuery(UserId, string.Empty, string.Empty);
        var response = new CurrentUserResponse(UserId, string.Empty, string.Empty, false);
        _mediatorMock.Setup(m => m.Send(expectedQuery, It.IsAny<CancellationToken>())).ReturnsAsync(response);

        // Act
        var result = await _controller.GetMe(CancellationToken.None);

        // Assert
        result.Should().BeOfType<OkObjectResult>().Which.Value.Should().BeSameAs(response);
        _mediatorMock.Verify(m => m.Send(expectedQuery, It.IsAny<CancellationToken>()), Times.Once);
    }

    /// <summary>
    /// Verifies that an <see cref="AuthenticationException"/> is thrown, and no query is dispatched,
    /// when the identity claims do not contain the user identifier.
    /// </summary>
    [Fact]
    public async Task GetMe_ShouldThrowAuthenticationException_WhenSubClaimIsMissing()
    {
        // Arrange
        SetCurrentUser(new Claim($"{ClaimsNamespace}email", Email));

        // Act
        var act = () => _controller.GetMe(CancellationToken.None);

        // Assert
        await act.Should().ThrowAsync<AuthenticationException>();
        _mediatorMock.Verify(m => m.Send(It.IsAny<GetCurrentUserQuery>(), It.IsAny<CancellationToken>()), Times.Never);
    }

    /// <summary>
    /// Sets the authenticated user of the controller to a principal with the given claims.
    /// </summary>
    /// <param name="claims">The claims of the current user.</param>
    private void SetCurrentUser(params Claim[] claims)
        => _controller.ControllerContext = new ControllerContext
        {
            HttpContext = new DefaultHttpContext
            {
                User = new ClaimsPrincipal(new ClaimsIdentity(claims, "Test"))
            }
        };
}
