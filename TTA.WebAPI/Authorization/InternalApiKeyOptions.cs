namespace TTA.WebAPI.Authorization;

/// <summary>
/// Configuration options for internal service-to-service API key authentication.
/// </summary>
/// <remarks>
/// Bound from the <see cref="SectionName"/> configuration section, falling back to the
/// <see cref="InternalApiKeyConstants.EnvironmentVariableName"/> environment variable.
/// A missing, blank or placeholder key leaves the scheme unconfigured and every protected request is rejected.
/// </remarks>
public sealed class InternalApiKeyOptions
{
    /// <summary>
    /// The configuration section name for these options.
    /// </summary>
    public const string SectionName = "InternalApi";

    private static readonly HashSet<string> PlaceholderValues = new(StringComparer.OrdinalIgnoreCase)
    {
        "changeme",
        "change-me",
        "replace-me",
        "your-internal-api-key",
        "<internal-api-key>"
    };

    /// <summary>
    /// Gets or sets the shared secret that internal service callers must present.
    /// </summary>
    public string? ApiKey { get; set; }

    /// <summary>
    /// Determines whether a usable (non-blank, non-placeholder) API key is configured.
    /// </summary>
    /// <returns><see langword="true"/> when the key can be used to authenticate callers; otherwise <see langword="false"/>.</returns>
    public bool HasUsableKey() =>
        !string.IsNullOrWhiteSpace(ApiKey) && !PlaceholderValues.Contains(ApiKey.Trim());
}
