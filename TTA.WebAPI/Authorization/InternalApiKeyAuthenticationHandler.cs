using Microsoft.AspNetCore.Authentication;
using Microsoft.Extensions.Options;
using System.Security.Claims;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;

namespace TTA.WebAPI.Authorization;

/// <summary>
/// Authenticates internal service callers by validating the <see cref="InternalApiKeyConstants.HeaderName"/> header
/// against the configured <see cref="InternalApiKeyOptions.ApiKey"/>.
/// </summary>
/// <remarks>
/// The comparison is constant-time and fails closed when no usable key is configured.
/// Key material is never logged or echoed.
/// </remarks>
/// <param name="options">The monitor for the authentication scheme options.</param>
/// <param name="logger">The logger factory.</param>
/// <param name="encoder">The URL encoder.</param>
/// <param name="apiKeyOptions">The monitor for the internal API key options.</param>
public sealed class InternalApiKeyAuthenticationHandler(
    IOptionsMonitor<AuthenticationSchemeOptions> options,
    ILoggerFactory logger,
    UrlEncoder encoder,
    IOptionsMonitor<InternalApiKeyOptions> apiKeyOptions)
    : AuthenticationHandler<AuthenticationSchemeOptions>(options, logger, encoder)
{
    private const string NotConfiguredMessage = "Internal API key is not configured.";
    private const string InvalidKeyMessage = "Invalid internal API key.";

    /// <summary>
    /// Validates the internal API key header and issues a service principal on success.
    /// </summary>
    /// <returns>
    /// A successful result for a matching key, <see cref="AuthenticateResult.NoResult"/> when the header is absent,
    /// or a failure when the server key is unusable or the presented key does not match.
    /// </returns>
    protected override Task<AuthenticateResult> HandleAuthenticateAsync()
    {
        var configuredKey = apiKeyOptions.CurrentValue;
        if (!configuredKey.HasUsableKey())
        {
            Logger.LogWarning("Rejecting internal API request: the internal API key is not configured.");
            return Task.FromResult(AuthenticateResult.Fail(NotConfiguredMessage));
        }

        if (!Request.Headers.TryGetValue(InternalApiKeyConstants.HeaderName, out var presentedValues))
        {
            return Task.FromResult(AuthenticateResult.NoResult());
        }

        if (presentedValues.Count != 1 || !KeysMatch(presentedValues[0], configuredKey.ApiKey!))
        {
            return Task.FromResult(AuthenticateResult.Fail(InvalidKeyMessage));
        }

        return Task.FromResult(AuthenticateResult.Success(CreateTicket()));
    }

    /// <summary>
    /// Compares two keys in constant time. Both keys are hashed with SHA-256 over their UTF-8 bytes first,
    /// so the comparison does not leak the configured key length.
    /// </summary>
    /// <param name="presented">The key presented by the caller.</param>
    /// <param name="expected">The configured key.</param>
    /// <returns><see langword="true"/> when the keys are equal; otherwise <see langword="false"/>.</returns>
    internal static bool KeysMatch(string? presented, string expected)
    {
        if (string.IsNullOrWhiteSpace(presented))
        {
            return false;
        }

        var presentedHash = SHA256.HashData(Encoding.UTF8.GetBytes(presented));
        var expectedHash = SHA256.HashData(Encoding.UTF8.GetBytes(expected));

        return CryptographicOperations.FixedTimeEquals(presentedHash, expectedHash);
    }

    private AuthenticationTicket CreateTicket()
    {
        var claims = new[] { new Claim(ClaimTypes.Name, InternalApiKeyConstants.ServicePrincipalName) };
        var identity = new ClaimsIdentity(claims, Scheme.Name);

        return new AuthenticationTicket(new ClaimsPrincipal(identity), Scheme.Name);
    }
}
