using FluentAssertions;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Authorization.Infrastructure;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using Moq;
using System.Security.Claims;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Enums;
using TTA.WebAPI.Authorization;

namespace TTA.WebAPI.Tests.Authorization;

/// <summary>
/// Unit tests for <see cref="StudioSnapshotAccessHandler"/>. The internal API key is verified by the real
/// <see cref="InternalApiKeyAuthenticationHandler"/> registered in the request services.
/// </summary>
public class StudioSnapshotAccessHandlerTests
{
    private const string ConfiguredKey = "unit-test-internal-api-key";
    private const string WrongKey = "unit-test-wrong-api-key";
    private const string UserId = "auth0|studio-user";

    private readonly Mock<IAccessService> _accessServiceMock = new();
    private readonly Mock<ILogger<StudioSnapshotAccessHandler>> _loggerMock = new();
    private readonly StudioSnapshotAccessHandler _handler;

    public StudioSnapshotAccessHandlerTests()
    {
        _handler = new StudioSnapshotAccessHandler(_accessServiceMock.Object, _loggerMock.Object);
    }

    /// <summary>
    /// Verifies that a valid internal key grants access to an anonymous caller, including the "authenticated user" requirement
    /// added by the controller-level attribute, and exposes the service principal to the request.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldSucceedAndSetServicePrincipal_WhenInternalKeyIsValidAndUserIsAnonymous()
    {
        // Arrange
        var httpContext = CreateHttpContext(ConfiguredKey, presentedKey: ConfiguredKey);
        var context = CreateContext(Anonymous(), httpContext, new DenyAnonymousAuthorizationRequirement());

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeTrue();
        httpContext.User.Identity!.IsAuthenticated.Should().BeTrue();
        httpContext.User.Identity.Name.Should().Be(InternalApiKeyConstants.ServicePrincipalName);
        VerifyAccessServiceNeverCalled();
    }

    /// <summary>
    /// Verifies that a valid internal key grants access to an authenticated non-admin user without replacing the user principal.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldSucceedAndKeepUserPrincipal_WhenInternalKeyIsValidAndUserIsAuthenticated()
    {
        // Arrange
        var user = Authenticated();
        var httpContext = CreateHttpContext(ConfiguredKey, presentedKey: ConfiguredKey);
        httpContext.User = user;
        var context = CreateContext(user, httpContext);

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeTrue();
        httpContext.User.Should().BeSameAs(user);
        VerifyAccessServiceNeverCalled();
    }

    /// <summary>
    /// Verifies that a wrong, blank or unverifiable key is rejected for an anonymous caller.
    /// </summary>
    /// <param name="serverKey">The key configured on the server.</param>
    /// <param name="presentedKey">The key presented by the caller.</param>
    [Theory]
    [InlineData(ConfiguredKey, WrongKey)]
    [InlineData(ConfiguredKey, "")]
    [InlineData(ConfiguredKey, "   ")]
    [InlineData(null, ConfiguredKey)]
    [InlineData("", "")]
    public async Task HandleAsync_ShouldNotSucceed_WhenInternalKeyIsRejectedAndUserIsAnonymous(string? serverKey, string presentedKey)
    {
        // Arrange
        var httpContext = CreateHttpContext(serverKey, presentedKey);
        var context = CreateContext(Anonymous(), httpContext, new DenyAnonymousAuthorizationRequirement());

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        context.PendingRequirements.Should().HaveCount(2);
        httpContext.User.Identity?.IsAuthenticated.Should().NotBe(true);
    }

    /// <summary>
    /// Verifies that an explicit rejected key fails closed: the Global Admin rights of the caller are never consulted.
    /// </summary>
    /// <param name="serverKey">The key configured on the server.</param>
    /// <param name="presentedKey">The key presented by the caller.</param>
    [Theory]
    [InlineData(ConfiguredKey, WrongKey)]
    [InlineData(ConfiguredKey, "")]
    [InlineData(null, ConfiguredKey)]
    public async Task HandleAsync_ShouldFailClosed_WhenGlobalAdminPresentsRejectedKey(string? serverKey, string presentedKey)
    {
        // Arrange
        SetupGlobalAccess(hasAccess: true);
        var context = CreateContext(Authenticated(), CreateHttpContext(serverKey, presentedKey));

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyAccessServiceNeverCalled();
    }

    /// <summary>
    /// Verifies that a Global Admin is granted access without the header, whether or not the server key is configured,
    /// and that the request cancellation token reaches the access service.
    /// </summary>
    /// <param name="serverKey">The key configured on the server.</param>
    /// <param name="claimType">The claim type that carries the user identifier.</param>
    [Theory]
    [InlineData(ConfiguredKey, ClaimTypes.NameIdentifier)]
    [InlineData(ConfiguredKey, "sub")]
    [InlineData(null, ClaimTypes.NameIdentifier)]
    public async Task HandleAsync_ShouldSucceed_WhenUserIsGlobalAdminWithoutHeader(string? serverKey, string claimType)
    {
        // Arrange
        using var cts = new CancellationTokenSource();
        var httpContext = CreateHttpContext(serverKey, presentedKey: null);
        httpContext.RequestAborted = cts.Token;
        _accessServiceMock
            .Setup(s => s.HasAccessAsync(UserId, AppRole.FullControl, TargetScope.Global, null, cts.Token))
            .ReturnsAsync(true);
        var context = CreateContext(Authenticated(claimType), httpContext);

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that an authenticated user without Global Admin rights is denied without an explicit failure.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldNotSucceed_WhenUserIsNotGlobalAdmin()
    {
        // Arrange
        SetupGlobalAccess(hasAccess: false);
        var context = CreateContext(Authenticated(), CreateHttpContext(ConfiguredKey, presentedKey: null));

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        context.HasFailed.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that an anonymous caller without the header is denied and no access policy is read.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldNotSucceed_WhenUserIsUnauthenticated()
    {
        // Arrange
        var context = CreateContext(Anonymous(), CreateHttpContext(ConfiguredKey, presentedKey: null));

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyAccessServiceNeverCalled();
    }

    /// <summary>
    /// Verifies that an authenticated principal without a user identifier claim is denied.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldNotSucceed_WhenUserIdentifierClaimIsMissing()
    {
        // Arrange
        var context = CreateContext(Authenticated("other-claim"), CreateHttpContext(ConfiguredKey, presentedKey: null));

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyAccessServiceNeverCalled();
    }

    /// <summary>
    /// Verifies that an unexpected access service error is logged and denies access.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldFailClosedAndLogError_WhenAccessServiceThrows()
    {
        // Arrange
        _accessServiceMock
            .Setup(s => s.HasAccessAsync(It.IsAny<string>(), It.IsAny<AppRole>(), It.IsAny<TargetScope>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(new InvalidOperationException("Database connection failed"));
        var context = CreateContext(Authenticated(), CreateHttpContext(ConfiguredKey, presentedKey: null));

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyErrorLogged(Times.Once());
    }

    /// <summary>
    /// Verifies that an aborted request is denied without being reported as an error.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldFailClosedWithoutError_WhenRequestIsAborted()
    {
        // Arrange
        var httpContext = CreateHttpContext(ConfiguredKey, presentedKey: null);
        httpContext.RequestAborted = new CancellationToken(canceled: true);
        _accessServiceMock
            .Setup(s => s.HasAccessAsync(It.IsAny<string>(), It.IsAny<AppRole>(), It.IsAny<TargetScope>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()))
            .ThrowsAsync(new OperationCanceledException());
        var context = CreateContext(Authenticated(), httpContext);

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyErrorLogged(Times.Never());
    }

    /// <summary>
    /// Verifies that a resource other than the HTTP context is ignored.
    /// </summary>
    [Fact]
    public async Task HandleAsync_ShouldNotSucceed_WhenResourceIsNotHttpContext()
    {
        // Arrange
        SetupGlobalAccess(hasAccess: true);
        var context = new AuthorizationHandlerContext([new StudioSnapshotAccessRequirement()], Authenticated(), "not-a-http-context");

        // Act
        await _handler.HandleAsync(context);

        // Assert
        context.HasSucceeded.Should().BeFalse();
        VerifyAccessServiceNeverCalled();
    }

    private static AuthorizationHandlerContext CreateContext(
        ClaimsPrincipal user, HttpContext httpContext, params IAuthorizationRequirement[] additionalRequirements) =>
        new([new StudioSnapshotAccessRequirement(), .. additionalRequirements], user, httpContext);

    private static ClaimsPrincipal Anonymous() => new(new ClaimsIdentity());

    private static ClaimsPrincipal Authenticated(string claimType = ClaimTypes.NameIdentifier) =>
        new(new ClaimsIdentity([new Claim(claimType, UserId)], "TestAuth"));

    private static DefaultHttpContext CreateHttpContext(string? serverKey, string? presentedKey)
    {
        var services = new ServiceCollection();
        services.AddLogging();
        services.Configure<InternalApiKeyOptions>(options => options.ApiKey = serverKey);
        services.AddAuthentication()
            .AddScheme<AuthenticationSchemeOptions, InternalApiKeyAuthenticationHandler>(InternalApiKeyConstants.SchemeName, _ => { });

        var httpContext = new DefaultHttpContext { RequestServices = services.BuildServiceProvider() };
        if (presentedKey is not null)
        {
            httpContext.Request.Headers[InternalApiKeyConstants.HeaderName] = presentedKey;
        }

        return httpContext;
    }

    private void SetupGlobalAccess(bool hasAccess) =>
        _accessServiceMock
            .Setup(s => s.HasAccessAsync(UserId, AppRole.FullControl, TargetScope.Global, null, It.IsAny<CancellationToken>()))
            .ReturnsAsync(hasAccess);

    private void VerifyAccessServiceNeverCalled() =>
        _accessServiceMock.Verify(
            s => s.HasAccessAsync(It.IsAny<string>(), It.IsAny<AppRole>(), It.IsAny<TargetScope>(), It.IsAny<Guid?>(), It.IsAny<CancellationToken>()),
            Times.Never);

    private void VerifyErrorLogged(Times times) =>
        _loggerMock.Verify(
            l => l.Log(LogLevel.Error, It.IsAny<EventId>(), It.IsAny<It.IsAnyType>(), It.IsAny<Exception?>(), It.IsAny<Func<It.IsAnyType, Exception?, string>>()),
            times);
}