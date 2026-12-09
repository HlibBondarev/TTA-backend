using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.Users.DTOs;
using TTA.BusinessLogic.Features.Users.Queries;
using TTA.Common.Extensions;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for operations on the authenticated user.
/// </summary>
/// <param name="mediator">The mediator instance for dispatching queries.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The validated Auth0 configuration settings.</param>
[Authorize]
[ApiController]
[Route("api/users")]
public class UsersController(
    IMediator mediator,
    ILogger<UsersController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly ILogger<UsersController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Retrieves the profile of the authenticated user together with their Global Admin status.
    /// </summary>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The profile of the authenticated user.</returns>
    /// <remarks>
    /// The profile is read from the stored user record. If the record does not exist yet, the values from the
    /// identity claims are returned instead. <c>isGlobalAdmin</c> is <c>true</c> only for an active
    /// <c>FullControl</c> policy for the <c>Global</c> scope.
    /// </remarks>
    /// <response code="200">Returns the profile of the authenticated user.</response>
    /// <response code="401">If the user is not authenticated or the identity claims do not contain the user identifier.</response>
    [HttpGet("me")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    [ProducesResponseType(typeof(CurrentUserResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public async Task<IActionResult> GetMe(CancellationToken cancellationToken)
    {
        var userId = this.GetUserId(_auth0Settings);
        var userClaims = this.GetUserClaims(_auth0Settings);

        _logger.LogInformation("Executing GetMe action for User {UserId}.", userId.MaskAuthId());

        var query = new GetCurrentUserQuery(userId, userClaims.Email, userClaims.Name);
        var result = await _mediator.Send(query, cancellationToken);

        return Ok(result);
    }
}
