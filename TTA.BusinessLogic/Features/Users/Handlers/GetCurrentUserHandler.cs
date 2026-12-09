using MediatR;
using Microsoft.Extensions.Logging;
using TTA.BusinessLogic.Features.Users.DTOs;
using TTA.BusinessLogic.Features.Users.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Extensions;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Users.Handlers;

/// <summary>
/// Handles <see cref="GetCurrentUserQuery"/> requests.
/// </summary>
/// <param name="userRepository">The repository used to load the stored user profile.</param>
/// <param name="matchAccessService">The service used to evaluate the Global Admin status.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
public class GetCurrentUserHandler(
    IUserRepository userRepository,
    IMatchAccessService matchAccessService,
    ILogger<GetCurrentUserHandler> logger)
    : IRequestHandler<GetCurrentUserQuery, CurrentUserResponse>
{
    private readonly IUserRepository _userRepository = userRepository;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
    private readonly ILogger<GetCurrentUserHandler> _logger = logger;

    /// <summary>
    /// Retrieves the stored profile of the authenticated user together with their Global Admin status.
    /// </summary>
    /// <param name="request">The query containing the user identifier and the claim-based fallback values.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>
    /// The stored profile of the user; when the user record does not exist, the profile built from the claim-based
    /// fallback values. The Global Admin status is evaluated in both cases.
    /// </returns>
    public async Task<CurrentUserResponse> Handle(GetCurrentUserQuery request, CancellationToken cancellationToken)
    {
        var maskedUserId = request.UserId.MaskAuthId();
        _logger.LogInformation("Retrieving the current user profile for User {UserId}.", maskedUserId);

        var user = await _userRepository.GetByIdAsync(request.UserId, cancellationToken);
        var isGlobalAdmin = await _matchAccessService.IsGlobalAdminAsync(request.UserId, cancellationToken);

        if (user is null)
        {
            // The authenticated caller is valid even when its record is missing (e.g. a cached session after a manual
            // deletion), so the profile is served from the identity claims instead of failing with 404.
            _logger.LogWarning("User {UserId} was not found in the database; falling back to identity claims.", maskedUserId);
            return new CurrentUserResponse(request.UserId, request.FallbackEmail, request.FallbackDisplayName, isGlobalAdmin);
        }

        return new CurrentUserResponse(user.Id, user.Email, user.DisplayName, isGlobalAdmin);
    }
}
