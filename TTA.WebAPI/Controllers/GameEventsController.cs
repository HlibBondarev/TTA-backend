using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.GameEvents.Commands;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Queries;
using TTA.BusinessLogic.Features.MatchLineups.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing specific game event operations.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="GameEventsController"/> class.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands and queries.</param>
/// <param name="matchAccessService">Service enforcing match management permissions.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class GameEventsController(
    IMediator mediator,
    IMatchAccessService matchAccessService,
    ILogger<GameEventsController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
    private readonly ILogger<GameEventsController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Retrieves detailed information about a specific game event by its unique identifier.
    /// </summary>
    /// <param name="id">The unique identifier of the game event.</param>
    /// <returns>A <see cref="GameEventResponse"/> containing event details.</returns>
    /// <response code="200">Returns the requested game event.</response>
    /// <response code="404">If the game event is not found.</response>
    [AllowAnonymous]
    [HttpGet("{id:guid}")]
    [ProducesResponseType(typeof(GameEventResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetById([FromRoute] Guid id)
    {
        _logger.LogInformation("Retrieving details for game event {Id}.", id);
        var result = await _mediator.Send(new GetGameEventByIdQuery(id));

        if (result == null) return NotFound($"Game event with ID {id} not found.");

        return Ok(result);
    }

    /// <summary>
    /// Deletes a game event from the system.
    /// Access is restricted to match managers (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="id">The unique identifier of the game event to delete.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A <see cref="NoContentResult"/> on success.</returns>
    /// <response code="204">If the deletion was successful.</response>
    /// <response code="400">If the event data is inconsistent (missing lineup entry).</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match of the event (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the game event or associated tournament is not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpDelete("{id:guid}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> Delete([FromRoute] Guid id, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Attempting to delete game event {Id} by match manager.", id);

        // 1. Fetch the event and check existence
        var gameEvent = await _mediator.Send(new GetGameEventByIdQuery(id), cancellationToken);
        if (gameEvent == null)
        {
            _logger.LogWarning("Deletion failed: Game event {Id} not found.", id);
            return NotFound($"Game event with ID {id} was not found.");
        }

        // 2. Retrieve the lineup entry and check for data integrity
        var lineupItem = await _mediator.Send(new GetMatchLineupByIdQuery(gameEvent.MatchLineupId), cancellationToken);
        if (lineupItem == null)
        {
            _logger.LogError("Data integrity error: Game event {Id} references non-existent lineup {LineupId}.", id, gameEvent.MatchLineupId);
            return BadRequest("The game event is invalid because its associated match lineup record is missing.");
        }

        // 3. Authorization: the current user must be allowed to modify the match of the event (throws NotFound/Forbidden)
        await _matchAccessService.EnsureCanManageMatchAsync(this.GetUserId(_auth0Settings), lineupItem.MatchId, cancellationToken);

        // 4. Capture the result of the deletion command
        var deleted = await _mediator.Send(new DeleteGameEventCommand(id), cancellationToken);

        if (!deleted)
        {
            _logger.LogWarning("Deletion failed for game event {Id} after validation.", id);
            return Conflict("The game event exists but could not be deleted, likely due to a conflict or internal state.");
        }

        _logger.LogInformation("Game event {Id} successfully deleted by match manager.", id);

        return NoContent();
    }
}
