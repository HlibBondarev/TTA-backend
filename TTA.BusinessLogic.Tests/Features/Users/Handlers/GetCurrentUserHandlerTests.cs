using FluentAssertions;
using Microsoft.Extensions.Logging;
using Moq;
using TTA.BusinessLogic.Features.Users.DTOs;
using TTA.BusinessLogic.Features.Users.Handlers;
using TTA.BusinessLogic.Features.Users.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Tests.Features.Users.Handlers;

/// <summary>
/// Unit tests for <see cref="GetCurrentUserHandler"/>.
/// </summary>
public class GetCurrentUserHandlerTests
{
    private const string UserId = "auth0|current-user";
    private const string StoredEmail = "stored@example.com";
    private const string StoredDisplayName = "Stored User";
    private const string ClaimEmail = "claim@example.com";
    private const string ClaimDisplayName = "Claim User";

    private readonly Mock<IUserRepository> _userRepositoryMock = new();
    private readonly Mock<IMatchAccessService> _matchAccessServiceMock = new();
    private readonly GetCurrentUserHandler _handler;

    public GetCurrentUserHandlerTests()
    {
        _handler = new GetCurrentUserHandler(
            _userRepositoryMock.Object,
            _matchAccessServiceMock.Object,
            Mock.Of<ILogger<GetCurrentUserHandler>>());
    }

    /// <summary>
    /// Verifies that the stored profile is returned with the Global Admin status reported by the access service.
    /// </summary>
    /// <param name="isGlobalAdmin">The Global Admin status reported by the access service.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task Handle_ShouldReturnStoredProfileWithGlobalAdminStatus_WhenUserExists(bool isGlobalAdmin)
    {
        // Arrange
        SetupStoredUser(new User { Id = UserId, Email = StoredEmail, DisplayName = StoredDisplayName });
        SetupGlobalAdmin(isGlobalAdmin);

        // Act
        var result = await _handler.Handle(CreateQuery(), CancellationToken.None);

        // Assert
        result.Should().Be(new CurrentUserResponse(UserId, StoredEmail, StoredDisplayName, isGlobalAdmin));
    }

    /// <summary>
    /// Verifies that the claim-based values are returned, together with the Global Admin status,
    /// when the user record does not exist.
    /// </summary>
    /// <param name="isGlobalAdmin">The Global Admin status reported by the access service.</param>
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task Handle_ShouldFallBackToClaimValues_WhenUserDoesNotExist(bool isGlobalAdmin)
    {
        // Arrange
        SetupStoredUser(null);
        SetupGlobalAdmin(isGlobalAdmin);

        // Act
        var result = await _handler.Handle(CreateQuery(), CancellationToken.None);

        // Assert
        result.Should().Be(new CurrentUserResponse(UserId, ClaimEmail, ClaimDisplayName, isGlobalAdmin));
    }

    /// <summary>
    /// Verifies that empty strings are returned for the profile fields when the user record does not exist
    /// and no claim-based fallback values were provided.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldReturnEmptyFallbackValues_WhenUserDoesNotExistAndNoClaimsProvided()
    {
        // Arrange
        SetupStoredUser(null);
        SetupGlobalAdmin(false);

        // Act
        var result = await _handler.Handle(new GetCurrentUserQuery(UserId), CancellationToken.None);

        // Assert
        result.Should().Be(new CurrentUserResponse(UserId, string.Empty, string.Empty, false));
    }

    /// <summary>
    /// Verifies that the cancellation token is propagated to both the user repository and the access service.
    /// </summary>
    [Fact]
    public async Task Handle_ShouldPropagateCancellationToken_ToRepositoryAndAccessService()
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        SetupStoredUser(new User { Id = UserId, Email = StoredEmail, DisplayName = StoredDisplayName });
        SetupGlobalAdmin(false);

        // Act
        await _handler.Handle(CreateQuery(), cts.Token);

        // Assert
        _userRepositoryMock.Verify(r => r.GetByIdAsync(UserId, cts.Token), Times.Once);
        _matchAccessServiceMock.Verify(s => s.IsGlobalAdminAsync(UserId, cts.Token), Times.Once);
    }

    private static GetCurrentUserQuery CreateQuery() => new(UserId, ClaimEmail, ClaimDisplayName);

    private void SetupStoredUser(User? user)
        => _userRepositoryMock
            .Setup(r => r.GetByIdAsync(UserId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(user);

    private void SetupGlobalAdmin(bool isGlobalAdmin)
        => _matchAccessServiceMock
            .Setup(s => s.IsGlobalAdminAsync(UserId, It.IsAny<CancellationToken>()))
            .ReturnsAsync(isGlobalAdmin);
}
