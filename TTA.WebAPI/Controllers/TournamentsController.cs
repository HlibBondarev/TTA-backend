using FluentValidation;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.BusinessLogic.Features.Teams.DTOs;
using TTA.BusinessLogic.Features.Tournaments.DTOs;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing tournament-related operations.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="TournamentsController"/> class.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands and queries.</param>
/// <param name="matchAccessService">Service enforcing tournament management permissions (tournament owner or Global Admin).</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class TournamentsController(
    IMediator mediator,
    IMatchAccessService matchAccessService,
    ILogger<TournamentsController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
    private readonly ILogger<TournamentsController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    /// <summary>
    /// Retrieves the tournament catalog, ordered by start date (newest first) and then by name.
    /// </summary>
    /// <param name="sportId">An optional sport identifier to filter by.</param>
    /// <param name="includeJit">Whether JIT Quick Match tournaments are included. Defaults to <c>false</c>.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The matching tournaments.</returns>
    /// <response code="200">Returns the list of tournaments. Returns an empty list if none match.</response>
    [AllowAnonymous]
    [HttpGet]
    [ProducesResponseType(typeof(IEnumerable<TournamentResponse>), StatusCodes.Status200OK)]
    public async Task<IActionResult> GetAll(
        [FromQuery] Guid? sportId,
        [FromQuery] bool includeJit = false,
        CancellationToken cancellationToken = default)
    {
        _logger.LogInformation("Executing GetAll action for tournaments (SportId: {SportId}, IncludeJit: {IncludeJit}).", sportId, includeJit);

        var result = await _mediator.Send(new GetTournamentsQuery(sportId, includeJit), cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the teams registered in the player rosters of a tournament, ordered by name.
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <param name="cancellationToken">The token to monitor for cancellation requests.</param>
    /// <returns>The teams registered in the tournament.</returns>
    /// <response code="200">Returns the list of teams. Returns an empty list if the tournament has no rosters.</response>
    /// <response code="404">If the tournament was not found.</response>
    [AllowAnonymous]
    [HttpGet("{tournamentId:guid}/teams")]
    [ProducesResponseType(typeof(IEnumerable<TeamResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetTeams([FromRoute] Guid tournamentId, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing GetTeams action for tournament {TournamentId}.", tournamentId);

        var result = await _mediator.Send(new GetTournamentTeamsQuery(tournamentId), cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Creates a new tournament.
    /// </summary>
    /// <param name="request">The tournament creation request data.</param>
    /// <param name="validator">The validator for the creation request.</param>
    /// <returns>The newly created tournament entity.</returns>
    /// <response code="201">Returns the created tournament.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="404">If the tournament or associated entities were not found.</response>
    /// <response code="409">If a tournament with the same name already exists.</response>
    [HttpPost]
    [ProducesResponseType(typeof(TournamentResponse), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> Create(
        [FromBody] CreateTournamentRequest request,
        [FromServices] IValidator<CreateTournamentRequest> validator)
    {
        _logger.LogInformation("Executing Create action for tournament: {Name}.", request.Name);

        // 1) Validate the incoming request
        var validationResult = await validator.ValidateAsync(request);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for CreateTournamentRequest: {Errors}.", validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2) Get User Id from custom claim
        string userId = this.GetUserId(_auth0Settings);

        // 3) Map the request to a command and send it to the mediator
        var command = request.ToCommand(userId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Updates an existing tournament.
    /// Allowed for the tournament owner or a Global Admin; the original owner is always preserved.
    /// </summary>
    /// <param name="id">The unique identifier of the tournament to update.</param>
    /// <param name="request">The tournament update request data.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The updated tournament entity.</returns>
    /// <response code="200">Returns the updated tournament.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is neither the tournament owner nor a Global Admin.</response>
    /// <response code="404">If the tournament or associated entities were not found.</response>
    /// <response code="409">If a tournament with the same name already exists.</response>
    [HttpPut("{id:guid}")]
    [ProducesResponseType(typeof(TournamentResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> Update(
        [FromRoute] Guid id,
        [FromBody] UpdateTournamentRequest request,
        [FromServices] IValidator<UpdateTournamentRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing Update action for tournament {Id}: {Name}.", id, request.Name);

        // 1) Validate the incoming request
        var validationResult = await validator.ValidateAsync(request, cancellationToken);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for UpdateTournamentRequest {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2) Get User Id from custom claim
        string userId = this.GetUserId(_auth0Settings);

        // 3) Map the request to a command and send it to the mediator
        var command = request.ToCommand(id, userId);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves a specific tournament by its unique identifier.
    /// </summary>
    /// <param name="id">The unique identifier of the tournament.</param>
    /// <returns>The tournament details.</returns>
    /// <response code="200">Returns the requested tournament.</response>
    /// <response code="404">If the tournament was not found.</response>
    [AllowAnonymous]
    [HttpGet("{id:guid}")]
    [ProducesResponseType(typeof(TournamentResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetById([FromRoute] Guid id)
    {
        _logger.LogInformation("Executing GetById action for Tournament {Id}.", id);

        var query = new GetTournamentByIdQuery(id);
        var result = await _mediator.Send(query);

        if (result == null)
        {
            return NotFound();
        }

        return Ok(result);
    }

    /// <summary>
    /// Schedules a new match.
    /// Allowed for the tournament owner or a Global Admin (also for JIT Quick Match sandbox tournaments).
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <param name="request">The match creation request data.</param>
    /// <param name="validator">The validator for the creation request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The newly created match entity.</returns>
    /// <response code="201">Returns the created match.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is neither the tournament owner nor a Global Admin.</response>
    /// <response code="404">If the tournament, teams or associated entities were not found.</response>
    /// <response code="409">If ScheduledAt is not within the tournament's active dates.</response>
    [HttpPost("{tournamentId:guid}/matches")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> ScheduleMatch(
        [FromRoute] Guid tournamentId,
        [FromBody] ScheduleMatchRequest request,
        [FromServices] IValidator<ScheduleMatchRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing Create action for match in tournament with ID: {TournamentId}.", tournamentId);

        // 1) Validate the incoming request
        var validationResult = await validator.ValidateAsync(request, cancellationToken);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for ScheduleMatchRequest in tournament with ID: {TournamentId}. Errors: {Errors}.", tournamentId, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2) Check the User access rights (tournament owner or Global Admin; throws NotFound/Forbidden)
        string userId = this.GetUserId(_auth0Settings);
        await _matchAccessService.EnsureCanManageTournamentAsync(userId, tournamentId, cancellationToken);

        // 3) Map the request to a command and send it to the mediator
        var command = request.ToCommand(tournamentId);
        var result = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Retrieves all matches scheduled for a specific tournament.
    /// </summary>
    /// <param name="tournamentId">The unique identifier of the tournament.</param>
    /// <returns>A list of matches with full details.</returns>
    /// <response code="200">Returns the list of matches.</response>
    /// <response code="404">If the tournament was not found.</response>
    [AllowAnonymous]
    [HttpGet("{tournamentId:guid}/matches")]
    [ProducesResponseType(typeof(IEnumerable<MatchWithDetailsResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatches([FromRoute] Guid tournamentId)
    {
        _logger.LogInformation("Executing GetMatches action for tournament {TournamentId}.", tournamentId);

        // Check if tournament exists first
        var tournamentQuery = new GetTournamentByIdQuery(tournamentId);
        var tournament = await _mediator.Send(tournamentQuery);

        if (tournament == null)
        {
            return NotFound();
        }

        // If tournament exists, retrieve matches
        var query = new GetTournamentMatchesQuery(tournamentId);
        var result = await _mediator.Send(query);

        return Ok(result);
    }
}