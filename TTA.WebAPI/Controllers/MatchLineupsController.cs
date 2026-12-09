using FluentValidation;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.MatchLineups.Commands;
using TTA.BusinessLogic.Features.MatchLineups.DTOs;
using TTA.BusinessLogic.Features.MatchLineups.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing specific entries in match lineups.
/// </summary>
/// <param name="mediator">The mediator instance for dispatching commands and queries.</param>
/// <param name="matchAccessService">Service enforcing match management permissions.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class MatchLineupsController(
    IMediator mediator,
    IMatchAccessService matchAccessService,
    ILogger<MatchLineupsController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
    private readonly ILogger<MatchLineupsController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Retrieves detailed information about a specific entry in the match lineup.
    /// </summary>
    /// <param name="id">The unique identifier of the match lineup entry.</param>
    /// <returns>The match lineup entry details.</returns>
    /// <response code="200">Returns the requested lineup entry.</response>
    /// <response code="404">If the lineup entry was not found.</response>
    [AllowAnonymous]
    [HttpGet("{id:guid}")]
    [ProducesResponseType(typeof(MatchLineupResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetById([FromRoute] Guid id)
    {
        _logger.LogInformation("Retrieving match lineup entry {Id}.", id);
        var query = new GetMatchLineupByIdQuery(id);
        var result = await _mediator.Send(query);

        return Ok(result);
    }

    /// <summary>
    /// Updates an existing entry in the match lineup (e.g., player's number or position).
    /// </summary>
    /// <param name="id">The unique identifier of the match lineup entry.</param>
    /// <param name="request">The updated information for the lineup entry.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The unique identifier of the updated entry.</returns>
    /// <response code="200">Returns the ID of the updated entry.</response>
    /// <response code="400">If the request data is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the entry or associated tournament was not found.</response>
    [HttpPut("{id:guid}")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> Update(
        [FromRoute] Guid id,
        [FromBody] UpdatePlayerInMatchLineupRequest request,
        [FromServices] IValidator<UpdatePlayerInMatchLineupRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Updating match lineup entry {Id}.", id);

        // 1. Validate the incoming request data
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for updating match lineup entry {Id}: {Errors}", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: the user must be allowed to modify the match of the entry (throws NotFound/Forbidden)
        await EnsureCanManageEntryMatchAsync(id, cancellationToken);

        // 3. Map the request to the command and send it through the mediator
        var command = request.ToCommand(id);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Removes a player from the match lineup.
    /// </summary>
    /// <param name="id">The unique identifier of the match lineup entry to delete.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The number of affected records.</returns>
    /// <response code="200">Returns the number of records removed.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the entry or associated tournament was not found.</response>
    [HttpDelete("{id:guid}")]
    [ProducesResponseType(typeof(bool), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> Delete([FromRoute] Guid id, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Deleting match lineup entry {Id}.", id);

        // 1. Authorization: the user must be allowed to modify the match of the entry (throws NotFound/Forbidden)
        await EnsureCanManageEntryMatchAsync(id, cancellationToken);

        // 2. Create and send the delete command through the mediator
        var command = new DeletePlayerFromMatchLineupCommand(id);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Ensures the current user may modify the match the lineup entry belongs to
    /// (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="entryId">The unique identifier of the lineup entry.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task that completes when access is granted.</returns>
    private async Task EnsureCanManageEntryMatchAsync(Guid entryId, CancellationToken cancellationToken)
    {
        // GetMatchLineupByIdQuery throws NotFoundException (404 via middleware) when the entry is missing
        var entry = await _mediator.Send(new GetMatchLineupByIdQuery(entryId), cancellationToken);

        await _matchAccessService.EnsureCanManageMatchAsync(this.GetUserId(_auth0Settings), entry.MatchId, cancellationToken);
    }
}
