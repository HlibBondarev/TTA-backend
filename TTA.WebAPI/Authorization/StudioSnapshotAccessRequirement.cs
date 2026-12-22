using Microsoft.AspNetCore.Authorization;

namespace TTA.WebAPI.Authorization;

/// <summary>
/// Represents the requirement to be either an internal service caller presenting a valid
/// <see cref="InternalApiKeyConstants.HeaderName"/> header or an authenticated Global Admin.
/// </summary>
public sealed class StudioSnapshotAccessRequirement : IAuthorizationRequirement;