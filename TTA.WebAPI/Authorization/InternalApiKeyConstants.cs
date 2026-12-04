namespace TTA.WebAPI.Authorization;

/// <summary>
/// Constants for the internal service-to-service API key authentication scheme.
/// </summary>
public static class InternalApiKeyConstants
{
    /// <summary>
    /// The name of the authentication scheme that validates the internal API key header.
    /// </summary>
    public const string SchemeName = "InternalApiKey";

    /// <summary>
    /// The HTTP request header that carries the internal API key.
    /// </summary>
    public const string HeaderName = "X-Internal-Api-Key";

    /// <summary>
    /// The authorization policy that requires an authenticated internal service caller.
    /// </summary>
    public const string PolicyName = "InternalService";

    /// <summary>
    /// The configuration key (environment variable) used as a fallback source of the internal API key.
    /// </summary>
    public const string EnvironmentVariableName = "INTERNAL_API_KEY";

    /// <summary>
    /// The name claim value assigned to the authenticated internal service principal.
    /// </summary>
    public const string ServicePrincipalName = "internal-service";
}
