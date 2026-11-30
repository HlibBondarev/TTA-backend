using FluentAssertions;
using Microsoft.AspNetCore.Authentication;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.Logging;
using Microsoft.Extensions.Options;
using Moq;
using System.Security.Claims;
using System.Text.Encodings.Web;
using TTA.WebAPI.Authorization;

namespace TTA.WebAPI.Tests.Authorization;

/// <summary>
/// Unit tests for <see cref="InternalApiKeyAuthenticationHandler"/>.
/// </summary>
public class InternalApiKeyAuthenticationHandlerTests
{
    private const string ConfiguredKey = "unit-test-internal-api-key";
    private const string WrongKey = "unit-test-wrong-api-key";

    /// <summary>
    /// Verifies that a request without the header produces no authentication result (and therefore a 401 challenge).
    /// </summary>
    [Fact]
    public async Task AuthenticateAsync_ShouldReturnNoResult_WhenHeaderIsMissing()
    {
        // Act
        var (result, _) = await AuthenticateAsync(ConfiguredKey, presentedKeys: null);

        // Assert
        result.Succeeded.Should().BeFalse();
        result.None.Should().BeTrue();
    }

    /// <summary>
    /// Verifies that a blank header value is rejected.
    /// </summary>
    [Theory]
    [InlineData("")]
    [InlineData("   ")]
    public async Task AuthenticateAsync_ShouldFail_WhenHeaderIsBlank(string presentedKey)
    {
        // Act
        var (result, _) = await AuthenticateAsync(ConfiguredKey, [presentedKey]);

        // Assert
        result.Succeeded.Should().BeFalse();
        result.Failure.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that a wrong key (same or different length) is rejected.
    /// </summary>
    [Theory]
    [InlineData(WrongKey)]
    [InlineData("short")]
    [InlineData(ConfiguredKey + "-suffix")]
    public async Task AuthenticateAsync_ShouldFail_WhenKeyDoesNotMatch(string presentedKey)
    {
        // Act
        var (result, _) = await AuthenticateAsync(ConfiguredKey, [presentedKey]);

        // Assert
        result.Succeeded.Should().BeFalse();
        result.Failure.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that sending the header more than once is rejected, even if one value matches.
    /// </summary>
    [Fact]
    public async Task AuthenticateAsync_ShouldFail_WhenHeaderHasMultipleValues()
    {
        // Act
        var (result, _) = await AuthenticateAsync(ConfiguredKey, [ConfiguredKey, ConfiguredKey]);

        // Assert
        result.Succeeded.Should().BeFalse();
    }

    /// <summary>
    /// Verifies that the scheme fails closed when the server key is unset, blank or a placeholder,
    /// even if the caller presents that same value.
    /// </summary>
    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    [InlineData("changeme")]
    public async Task AuthenticateAsync_ShouldFailClosed_WhenServerKeyIsNotConfigured(string? serverKey)
    {
        // Act
        var (result, _) = await AuthenticateAsync(serverKey, [serverKey ?? string.Empty]);

        // Assert
        result.Succeeded.Should().BeFalse();
        result.Failure.Should().NotBeNull();
    }

    /// <summary>
    /// Verifies that the correct key authenticates an internal service principal.
    /// </summary>
    [Fact]
    public async Task AuthenticateAsync_ShouldSucceedWithServicePrincipal_WhenKeyMatches()
    {
        // Act
        var (result, _) = await AuthenticateAsync(ConfiguredKey, [ConfiguredKey]);

        // Assert
        result.Succeeded.Should().BeTrue();
        result.Principal!.Identity!.IsAuthenticated.Should().BeTrue();
        result.Principal.Identity.AuthenticationType.Should().Be(InternalApiKeyConstants.SchemeName);
        result.Principal.FindFirst(ClaimTypes.Name)!.Value.Should().Be(InternalApiKeyConstants.ServicePrincipalName);
        result.Ticket!.AuthenticationScheme.Should().Be(InternalApiKeyConstants.SchemeName);
    }

    /// <summary>
    /// Verifies that neither the configured nor the presented key appears in logs or failure messages.
    /// </summary>
    [Theory]
    [InlineData(ConfiguredKey, WrongKey)]
    [InlineData(ConfiguredKey, ConfiguredKey)]
    [InlineData("changeme", WrongKey)]
    public async Task AuthenticateAsync_ShouldNeverLogOrEchoKeys(string serverKey, string presentedKey)
    {
        // Act
        var (result, logs) = await AuthenticateAsync(serverKey, [presentedKey]);

        // Assert
        var failureMessage = result.Failure?.Message ?? string.Empty;
        failureMessage.Should().NotContain(serverKey).And.NotContain(presentedKey);
        logs.Should().NotContain(line => line.Contains(serverKey) || line.Contains(presentedKey));
    }

    /// <summary>
    /// Verifies the constant-time key comparison helper.
    /// </summary>
    [Theory]
    [InlineData(ConfiguredKey, true)]
    [InlineData(WrongKey, false)]
    [InlineData(null, false)]
    [InlineData("", false)]
    public void KeysMatch_ShouldReturnExpected(string? presentedKey, bool expected)
    {
        // Act
        var matches = InternalApiKeyAuthenticationHandler.KeysMatch(presentedKey, ConfiguredKey);

        // Assert
        matches.Should().Be(expected);
    }

    private static async Task<(AuthenticateResult Result, IReadOnlyList<string> Logs)> AuthenticateAsync(
        string? serverKey,
        string[]? presentedKeys)
    {
        var schemeOptions = new Mock<IOptionsMonitor<AuthenticationSchemeOptions>>();
        schemeOptions.Setup(o => o.Get(It.IsAny<string>())).Returns(new AuthenticationSchemeOptions());

        var apiKeyOptions = new Mock<IOptionsMonitor<InternalApiKeyOptions>>();
        apiKeyOptions.Setup(o => o.CurrentValue).Returns(new InternalApiKeyOptions { ApiKey = serverKey });

        var logProvider = new CapturingLoggerProvider();
        using var loggerFactory = LoggerFactory.Create(b => b.AddProvider(logProvider).SetMinimumLevel(LogLevel.Trace));

        var handler = new InternalApiKeyAuthenticationHandler(
            schemeOptions.Object, loggerFactory, UrlEncoder.Default, apiKeyOptions.Object);

        var context = new DefaultHttpContext();
        if (presentedKeys is not null)
        {
            context.Request.Headers[InternalApiKeyConstants.HeaderName] = presentedKeys;
        }

        var scheme = new AuthenticationScheme(
            InternalApiKeyConstants.SchemeName, null, typeof(InternalApiKeyAuthenticationHandler));
        await handler.InitializeAsync(scheme, context);

        var result = await handler.AuthenticateAsync();

        return (result, logProvider.Lines);
    }

    private sealed class CapturingLoggerProvider : ILoggerProvider
    {
        private readonly List<string> _lines = [];

        public IReadOnlyList<string> Lines => _lines;

        public ILogger CreateLogger(string categoryName) => new CapturingLogger(_lines);

        public void Dispose()
        {
            // Nothing to dispose.
        }

        private sealed class CapturingLogger(List<string> lines) : ILogger
        {
            public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;

            public bool IsEnabled(LogLevel logLevel) => true;

            public void Log<TState>(
                LogLevel logLevel,
                EventId eventId,
                TState state,
                Exception? exception,
                Func<TState, Exception?, string> formatter) =>
                lines.Add(formatter(state, exception) + exception);
        }
    }
}
