namespace TTA.BusinessLogic.Features.Users.DTOs;

/// <summary>
/// Data transfer object representing the profile of the authenticated user.
/// </summary>
/// <param name="Id">The unique identifier of the user (Auth0 sub).</param>
/// <param name="Email">The user's email address.</param>
/// <param name="DisplayName">The user's display name.</param>
/// <param name="IsGlobalAdmin">
/// <c>true</c> if the user holds an active <c>FullControl</c> policy for the <c>Global</c> scope; otherwise, <c>false</c>.
/// </param>
public record CurrentUserResponse(string Id, string Email, string DisplayName, bool IsGlobalAdmin);
