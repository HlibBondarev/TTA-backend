namespace TTA.WebAPI.Authorization;

/// <summary>
/// Names of the application authorization policies.
/// </summary>
public static class AuthorizationPolicies
{
    /// <summary>
    /// Requires an authenticated user with full control over the Global scope.
    /// </summary>
    public const string GlobalAdmin = "GlobalAdmin";

    /// <summary>
    /// Requires either a valid internal API key or an authenticated Global Admin.
    /// </summary>
    public const string StudioSnapshot = "StudioSnapshot";
}