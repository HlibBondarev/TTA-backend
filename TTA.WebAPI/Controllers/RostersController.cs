using FluentValidation;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.Rosters.Commands;
using TTA.BusinessLogic.Features.Rosters.DTOs;
using TTA.BusinessLogic.Features.Rosters.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.DataAccess.Models;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing player rosters within the context of specific tournaments.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="RostersController"/> class.
/// Roster mutations require tournament management rights (tournament owner or Global Admin), including the shared
/// JIT Quick Match sandbox rosters; team-scoped policies (such as <c>TeamEditor</c>) are not sufficient.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands.</param>
/// <param name="matchAccessService">Service enforcing tournament management permissions.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/tournaments/{tournamentId:guid}/rosters")]
public class RostersController(
    IMediator mediator,
    IMatchAccessService matchAccessService,
    ILogger<RostersController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
    private readonly ILogger<RostersController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Registers a player to a team's roster for the specified tournament.
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament (from route).</param>
    ///  <param name="teamId">The team identifier.</param>
    /// <param name="request">The roster assignment details.</param>
    /// <param name="validator">The validator for the incoming request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The unique identifier of the created roster record.</returns>
    /// <response code="201">Successfully assigned the player to the roster.</response>
    /// <response code="400">If the tournament has ended or the request data fails validation.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is neither the tournament owner nor a Global Admin.</response>
    /// <response code="404">If the tournament, team, or player was not found.</response>
    /// <response code="409">If there is a conflict with jersey numbers or player registration.</response>
    [HttpPost("{teamId:guid}")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> AddPlayer(
        [FromRoute] Guid tournamentId,
        [FromRoute] Guid teamId,
        [FromBody] AddPlayerToRosterRequest request,
        [FromServices] IValidator<AddPlayerToRosterRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Validating and processing roster assignment for Player {PlayerId} in Team {TeamId} for Tournament {TournamentId}.",
            request.PlayerId, teamId, tournamentId);

        // 1. Validate the request DTO using the injected validator
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for AddPlayerToRosterRequest: {Errors}.", validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: tournament owner or Global Admin (throws NotFound/Forbidden)
        await EnsureCanManageTournamentAsync(tournamentId, cancellationToken);

        // 3. Map DTO and Route param to Command
        var command = request.ToCommand(tournamentId, teamId);

        // 4. Dispatch to Handler
        var result = await _mediator.Send(command, cancellationToken);

        _logger.LogInformation("Successfully created roster assignment {RosterId} for Tournament {TournamentId}.",
            result, tournamentId);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Retrieves the roster for a specific team in the tournament.
    /// </summary>
    /// <param name="tournamentId">The tournament identifier.</param>
    /// <param name="teamId">The team identifier.</param>
    /// <response code="200">Returns the team roster.</response>
    [AllowAnonymous]
    [HttpGet("{teamId:guid}")]
    [ProducesResponseType(typeof(IEnumerable<RosterPlayerResponse>), StatusCodes.Status200OK)]
    public async Task<IActionResult> GetTeamRoster(
        [FromRoute] Guid tournamentId,
        [FromRoute] Guid teamId)
    {
        _logger.LogInformation("Fetching roster for Team {TeamId} in Tournament {TournamentId}.", teamId, tournamentId);

        var query = new GetTeamRosterQuery(tournamentId, teamId);
        var result = await _mediator.Send(query);

        return Ok(result);
    }

    /// <summary>
    /// Removes a player from the tournament roster.
    /// </summary>
    /// <param name="tournamentId">The tournament identifier.</param>
    /// <param name="teamId">The team identifier.</param>
    /// <param name="playerId">The player identifier.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <response code="204">Player successfully removed.</response>
    /// <response code="400">If the player cannot be removed from the roster.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is neither the tournament owner nor a Global Admin.</response>
    /// <response code="404">If the tournament was not found.</response>
    [HttpDelete("{teamId:guid}/{playerId:guid}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> RemovePlayer(
        [FromRoute] Guid tournamentId,
        [FromRoute] Guid teamId,
        [FromRoute] Guid playerId,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Removing player {PlayerId} from team {TeamId} in tournament {TournamentId}.", playerId, teamId, tournamentId);

        // Authorization: tournament owner or Global Admin (throws NotFound/Forbidden)
        await EnsureCanManageTournamentAsync(tournamentId, cancellationToken);

        await _mediator.Send(new RemovePlayerFromRosterCommand(tournamentId, teamId, playerId), cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Ensures the current user may manage the tournament (tournament owner or Global Admin).
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The authorized tournament.</returns>
    private Task<Tournament> EnsureCanManageTournamentAsync(Guid tournamentId, CancellationToken cancellationToken)
        => _matchAccessService.EnsureCanManageTournamentAsync(this.GetUserId(_auth0Settings), tournamentId, cancellationToken);
}