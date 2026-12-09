using MediatR;
using TTA.BusinessLogic.Features.Users.DTOs;

namespace TTA.BusinessLogic.Features.Users.Queries;

/// <summary>
/// Query to retrieve the profile and Global Admin status of the authenticated user.
/// </summary>
/// <param name="UserId">The unique identifier of the authenticated user (Auth0 sub).</param>
/// <param name="FallbackEmail">The email from the identity claims, used when the user record does not exist.</param>
/// <param name="FallbackDisplayName">The display name from the identity claims, used when the user record does not exist.</param>
public record GetCurrentUserQuery(string UserId, string FallbackEmail = "", string FallbackDisplayName = "")
    : IRequest<CurrentUserResponse>;
