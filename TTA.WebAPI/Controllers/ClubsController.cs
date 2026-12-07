using FluentValidation;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.Clubs.Commands;
using TTA.BusinessLogic.Features.Clubs.DTOs;
using TTA.BusinessLogic.Features.Players.Commands;
using TTA.BusinessLogic.Features.Clubs.Queries;
using TTA.BusinessLogic.Features.Players.DTOs;
using TTA.BusinessLogic.Features.Teams.Commands;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Teams.Queries;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing club-related operations.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="ClubsController"/> class.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The validated Auth0 configuration settings.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class ClubsController(
    IMediator mediator,
    ILogger<ClubsController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly ILogger<ClubsController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Retrieves all clubs ordered by name.
    /// </summary>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The list of clubs.</returns>
    /// <response code="200">Returns the list of clubs. Returns an empty list if none exist.</response>
    [AllowAnonymous]
    [HttpGet]
    [ProducesResponseType(typeof(IEnumerable<ClubResponse>), StatusCodes.Status200OK)]
    public async Task<IActionResult> GetAll(CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing GetAll action for clubs.");

        var result = await _mediator.Send(new GetClubsQuery(), cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the teams of a specific club ordered by name.
    /// </summary>
    /// <param name="clubId">The unique identifier of the club.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The teams belonging to the club.</returns>
    /// <response code="200">Returns the list of teams. Returns an empty list if the club has no teams.</response>
    /// <response code="404">If the club was not found.</response>
    [AllowAnonymous]
    [HttpGet("{clubId:guid}/teams")]
    [ProducesResponseType(typeof(IEnumerable<TeamResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetTeams([FromRoute] Guid clubId, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing GetTeams action for club {ClubId}.", clubId);

        var result = await _mediator.Send(new GetTeamsByClubQuery(clubId), cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Creates a new club and assigns the current user as the owner.
    /// </summary>
    /// <param name="request">The club creation request data.</param>
    /// <param name="validator">The validator for the creation request (injected via method).</param>
    /// <returns>The unique identifier of the newly created club.</returns>
    /// <response code="201">Returns the unique identifier of the created club.</response>
    /// <response code="400">If the request data is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="409">If a club with the same name already exists.</response>
    [HttpPost]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> Create(
        [FromBody] CreateClubRequest request,
        [FromServices] IValidator<CreateClubRequest> validator)
    {
        _logger.LogInformation("Starting Create action in {ControllerName} for Club: {ClubName}.",
            nameof(ClubsController), request.Name);

        // Explicitly validate the incoming request
        var validationResult = await validator.ValidateAsync(request);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for CreateClubRequest: {Errors}.",
                validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        var userClaims = this.GetUserClaims(_auth0Settings);

        // Extracting all necessary user info for JIT user creation
        // 1. Get User Id from custom claim
        var userId = userClaims.Id;
        if (string.IsNullOrEmpty(userId))
        {
            _logger.LogError("Failed to extract User ID from claims for an authorized request.");
            return Unauthorized("User identifier missing from token.");
        }
        // 2. Get Email from custom claim
        var userEmail = userClaims.Email;
        if (string.IsNullOrEmpty(userEmail))
        {
            _logger.LogError("Failed to extract User email from claims for an authorized request.");
            return Unauthorized("User email missing from token.");
        }
        // 3. Get Full Name from our new custom claim
        var userName = userClaims.Name != string.Empty ? userClaims.Name : userEmail;

        // Map DTO to Command and dispatch via MediatR
        var command = new CreateClubCommand(
        request.Name,
        request.CityId,
        userId,
        userEmail,
        userName);

        _logger.LogInformation("Dispatching CreateClubCommand for User: {UserId}.", userId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Creates a new team within a specific club.
    /// </summary>
    /// <param name="clubId">The unique identifier of the club where the team is being created.</param>
    /// <param name="request">The team creation request data.</param>
    /// <param name="validator">The validator for the team creation request.</param>
    /// <returns>The unique identifier of the newly created team.</returns>
    /// <remarks>
    /// Access is restricted to users with administrative rights ("ClubAdmin" policy) over the specified club.
    /// </remarks>
    /// <response code="201">Returns the unique identifier of the created team.</response>
    /// <response code="400">If the request data is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user does not have permission to manage this club.</response>
    [HttpPost("{clubId:guid}/teams")]
    [Authorize(Policy = "ClubAdmin")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    public async Task<IActionResult> CreateTeam(
        [FromRoute] Guid clubId,
        [FromBody] CreateTeamRequest request,
        [FromServices] IValidator<CreateTeamRequest> validator)
    {
        _logger.LogInformation("Executing CreateTeam action for Club {ClubId}.", clubId);

        var validationResult = await validator.ValidateAsync(request);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for CreateTeamRequest in Club {ClubId}: {Errors}.",
                clubId, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        var command = new CreateTeamCommand(
            clubId,
            request.Name,
            request.SportId,
            request.MinBirthYear,
            request.Gender);

        _logger.LogInformation("Dispatching CreateTeamCommand for Club: {ClubId}.", clubId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Registers a new player within a specific club context.
    /// </summary>
    /// <param name="clubId">The unique identifier of the club where the player will be registered.</param>
    /// <param name="request">The player creation request data.</param>
    /// <param name="validator">The validator for the player creation request.</param>
    /// <returns>The unique identifier of the newly created player.</returns>
    /// <remarks>
    /// This endpoint is protected by the "ClubAdmin" policy. 
    /// The user must have 'FullControl' permissions for the club specified in the route.
    /// </remarks>
    /// <response code="201">Returns the unique identifier of the created player.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user does not have administrative rights over this club.</response>
    /// <response code="409">If a player creation conflict occurs.</response>
    [HttpPost("{clubId:guid}/players")]
    [Authorize(Policy = "ClubAdmin")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> CreatePlayer(
        [FromRoute] Guid clubId,
        [FromBody] CreatePlayerRequest request,
        [FromServices] IValidator<CreatePlayerRequest> validator)
    {
        _logger.LogInformation("Executing CreatePlayer action for a new player in Club {ClubId}.", clubId);

        var validationResult = await validator.ValidateAsync(request);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for CreatePlayerRequest in Club {ClubId}: {Errors}.",
                clubId, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // Use clubId from the route to ensure the player is added to the authorized club
        var command = new CreatePlayerCommand(
            clubId,
            request.FirstName,
            request.LastName,
            request.BirthDate,
            request.Gender);

        _logger.LogInformation("Dispatching CreatePlayerCommand for Club: {ClubId}.", clubId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }
}