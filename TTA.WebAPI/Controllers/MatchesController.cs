using FluentValidation;
using MediatR;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using TTA.BusinessLogic.Features.EventDefinitions.DTOs;
using TTA.BusinessLogic.Features.EventDefinitions.Queries;
using TTA.BusinessLogic.Features.GameEvents.Commands;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.GameEvents.Queries;
using TTA.BusinessLogic.Features.Matches.Commands;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.Matches.Queries;
using TTA.BusinessLogic.Features.MatchLineups.DTOs;
using TTA.BusinessLogic.Features.MatchLineups.Queries;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.Queries;
using TTA.BusinessLogic.Features.TimeAnchors.Commands;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.Queries;
using TTA.BusinessLogic.Features.Tournaments.Queries;
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Enums;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing specific match operations and results.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="MatchesController"/> class.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands and queries.</param>
/// <param name="accessService">Service for validating user access and permissions related to matches.</param>  
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class MatchesController(
    IMediator mediator,
    IAccessService accessService,
    ILogger<MatchesController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IAccessService _accessService = accessService;
    private readonly ILogger<MatchesController> _logger = logger;
    private readonly Auth0Settings _auth0Settings = auth0Settings;

    #region Match section

    // ==========================================================================================
    // Match section
    // ==========================================================================================

    /// <summary>
    /// Retrieves detailed information about a specific match.
    /// </summary>
    /// <param name="id">The unique identifier of the match.</param>
    /// <returns>Detailed match information including team names.</returns>
    /// <response code="200">Returns the requested match details.</response>
    /// <response code="404">If the match was not found.</response>
    [AllowAnonymous]
    [HttpGet("{id:guid}")]
    [ProducesResponseType(typeof(MatchWithDetailsResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetById([FromRoute] Guid id)
    {
        _logger.LogInformation("Executing GetById action for match {Id}.", id);
        var query = new GetMatchByIdWithDetailsQuery(id);
        var result = await _mediator.Send(query);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the lineup protocol for a specific team participating in a match.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <returns>The lineup protocol for the specified team in the match.</returns>
    /// <response code="200">Returns the team lineup for the match.</response>
    /// <response code="404">If the match or team was not found or team is not a participant.</response> 
    [AllowAnonymous]
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/lineup")]
    [ProducesResponseType(typeof(IEnumerable<MatchLineupResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetTeamMatchLineup([FromRoute] Guid matchId, [FromRoute] Guid teamId)
    {
        _logger.LogInformation("Retrieving lineup for team {TeamId} in match {MatchId}.", teamId, matchId);
        var query = new GetTeamMatchLineupQuery(matchId, teamId);
        var result = await _mediator.Send(query);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the sport-agnostic match analysis snapshot for a match and a tracked team: match context, teams,
    /// sport, the actual sport configuration, the tracked team lineup and the system-level event definitions.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the tracked team.</param>
    /// <param name="validator">The validator for the snapshot query.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The match analysis snapshot; the lineup is an empty collection when the tracked team has no lineup entries.</returns>
    /// <response code="200">Returns the match analysis snapshot.</response>
    /// <response code="400">If the match or team identifier is empty.</response>
    /// <response code="401">If the <c>X-Internal-Api-Key</c> header is missing or invalid, or no server key is configured.</response>
    /// <response code="404">If the match was not found or the team is not a participant.</response>
    /// <remarks>
    /// Service-to-service endpoint: requires the internal API key in the <c>X-Internal-Api-Key</c> header.
    /// A user JWT alone does not grant access.
    /// </remarks>
    [Authorize(Policy = InternalApiKeyConstants.PolicyName)]
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/analysis-snapshot")]
    [ProducesResponseType(typeof(MatchAnalysisSnapshotResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatchAnalysisSnapshot(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<GetMatchAnalysisSnapshotQuery> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving analysis snapshot for team {TeamId} in match {MatchId}.", teamId, matchId);

        var query = new GetMatchAnalysisSnapshotQuery(matchId, teamId);
        var validationResult = await validator.ValidateAsync(query, cancellationToken);
        if (!validationResult.IsValid)
        {
            return BadRequest(validationResult.ToDictionary());
        }

        var result = await _mediator.Send(query, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Adds a player from the tournament roster to the match protocol.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="playerRosterId">The unique identifier of the player in the tournament roster.</param>
    /// <param name="request">The request containing details for adding the player to the lineup.</param>
    /// <param name="validator">The validator for the create match lineup request.</param>
    /// <returns>The unique identifier of the added player in the match lineup.</returns>
    /// <response code="200">Returns the ID of the added player in the match lineup.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is not the owner of the tournament.</response>
    /// <response code="404">If the match or player was not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpPost("{matchId:guid}/lineups/{playerRosterId:guid}")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> AddPlayerToLineup(
        [FromRoute] Guid matchId,
        [FromRoute] Guid playerRosterId,
        [FromBody] AddPlayerToMatchLineupRequest request,
        [FromServices] IValidator<AddPlayerToMatchLineupRequest> validator)
    {
        _logger.LogInformation("Executing AddPlayerToLineup action for adding player {PlayerRosterId} to match {MatchId}.",
            playerRosterId, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request);
        if (!validationResult.IsValid) return BadRequest(validationResult.Errors);

        // 2. Authorization: Validate that the current user is the owner of the tournament associated with this match
        var authResult = await ValidateTournamentOwnership(matchId);
        if (authResult != null) return authResult;

        // 3. Map request to command and execute
        var command = request.ToCommand(matchId, playerRosterId);

        // Note: The handler for AddPlayerToMatchLineupCommand handles match and player existence checks
        var result = await _mediator.Send(command);

        return Ok(result);
    }

    /// <summary>
    /// Copies a specific selection of players from a team's tournament roster to the match protocol.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="request">The request body containing the list of selected player roster IDs.</param>
    /// <returns>The number of players successfully added to the match lineup.</returns>
    /// <response code="200">Returns the number of players added to the match lineup.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is not the owner of the tournament.</response>
    /// <response code="404">If the match or team was not found.</response>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/lineup/copy")]
    [ProducesResponseType(typeof(int), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> CopyFromRoster(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromBody] CopyTeamRosterToMatchLineupRequest request,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Requested bulk copy of {Count} selected players for Team {TeamId} into Match {MatchId}.",
            request.PlayerRosterIds.Count(), teamId, matchId);

        // Verify that the team is actually a participant in this specific match
        var participationError = await ValidateTeamParticipation(matchId, teamId, cancellationToken);
        if (participationError != null) return participationError;

        // Validate tournament ownership before proceeding with the operation
        var validationResult = await ValidateTournamentOwnership(matchId);
        if (validationResult != null) return validationResult;

        // Map the request DTO to the business logic command
        var command = request.ToCommand(matchId, teamId);

        // Execute the command via Mediator
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Copies selected players to the match lineup. 
    /// This endpoint is specifically for team representatives/editors.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="request">The request body containing selected player roster IDs.</param>
    /// <returns>The number of players successfully added to the match lineup.</returns>
    /// <response code="200">Returns the count of players added.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the request is not authenticated.</response>
    /// <response code="403">If the user is not authorized as a Team Editor for this team.</response>
    /// <response code="404">If the match or team is not found.</response>
    [Authorize(Policy = "TeamEditor")]
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/lineup/copy-by-team")]
    [ProducesResponseType(typeof(int), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> CopyFromRosterByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromBody] CopyTeamRosterToMatchLineupRequest request,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Team Editor requested copy of {Count} players for Team {TeamId} in Match {MatchId}.",
            request.PlayerRosterIds.Count(), teamId, matchId);

        // Verify that the team is actually a participant in this specific match
        var participationError = await ValidateTeamParticipation(matchId, teamId, cancellationToken);
        if (participationError != null) return participationError;

        // Map the request DTO to the business logic command
        var command = request.ToCommand(matchId, teamId);

        // Execute the command via Mediator
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Records the score and conditions for an existing match.
    /// Access is allowed for the tournament owner or an authorized editor of either participating team.
    /// </summary>
    /// <param name="id">The unique identifier of the match.</param>
    /// <param name="request">The request containing scores and weather conditions.</param>
    /// <param name="validator">The validator for the record result request.</param>
    /// <returns>The unique identifier of the updated match.</returns>
    /// <response code="200">Returns the ID of the updated match.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is not the tournament owner or an authorized editor of either participating team.</response>
    /// <response code="404">If the match or associated tournament was not found.</response>
    [HttpPut("{id:guid}/result")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> RecordResult(
        [FromRoute] Guid id,
        [FromBody] RecordMatchResultRequest request,
        [FromServices] IValidator<RecordMatchResultRequest> validator)
    {
        _logger.LogInformation("Executing RecordResult action for match {Id}.", id);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for RecordMatchResultRequest {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: Validate match edit access permissions
        var authResult = await ValidateMatchEditAccess(id);
        if (authResult != null) return authResult;

        // 3. Map request to command and execute
        var command = request.ToCommand(id);
        var result = await _mediator.Send(command);

        return Ok(result);
    }

    /// <summary>
    /// Creates a quick match on top of the seeded quick match sandbox (teams, JIT tournament and rosters) for the sport configuration.
    /// </summary>
    /// <param name="request">The quick match request parameters.</param>
    /// <param name="validator">The fluent validator instance for quick match request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The created quick match response DTO.</returns>
    [HttpPost("quick")]
    [ProducesResponseType(typeof(QuickMatchResponse), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public async Task<ActionResult<QuickMatchResponse>> CreateQuickMatch(
        [FromBody] CreateQuickMatchRequest request,
        [FromServices] IValidator<CreateQuickMatchRequest> validator,
        CancellationToken cancellationToken)
    {
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            return BadRequest(validationResult.Errors);
        }

        var (userId, userEmail, userName) = this.GetUserClaims(_auth0Settings);

        if (string.IsNullOrWhiteSpace(userId) || string.IsNullOrWhiteSpace(userEmail))
        {
            return Unauthorized("Valid user identification claims are required.");
        }

        var command = request.ToCommand(
            userId,
            userEmail,
            string.IsNullOrWhiteSpace(userName) ? userEmail : userName);

        var result = await _mediator.Send(command, cancellationToken);

        return CreatedAtAction(
            nameof(GetById),
            new { id = result.Id },
            result);
    }

    /// <summary>
    /// Retrieves the team summary TTA report for a specific match and team.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A collection of team summary report response entries.</returns>
    /// <response code="200">Returns the team summary report successfully.</response>
    /// <response code="404">If the match or team was not found.</response>
    [AllowAnonymous]
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/reports/summary")]
    [ProducesResponseType(typeof(IEnumerable<TeamMatchSummaryReportResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetTeamSummaryReport([FromRoute] Guid matchId, [FromRoute] Guid teamId, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving team summary report for team {TeamId} in match {MatchId}.", teamId, matchId);
        var query = new GetTeamSummaryReportQuery(matchId, teamId);
        var result = await _mediator.Send(query, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the detailed player TTA report for a specific match lineup entry.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="matchLineupId">The unique identifier of the match lineup entry.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The detailed player report response including event chronologies.</returns>
    /// <response code="200">Returns the detailed player report successfully.</response>
    /// <response code="404">If the match or lineup entry was not found.</response>
    [AllowAnonymous]
    [HttpGet("{matchId:guid}/lineups/{matchLineupId:guid}/reports/detailed")]
    [ProducesResponseType(typeof(PlayerDetailedMatchReportResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetPlayerDetailedReport([FromRoute] Guid matchId, [FromRoute] Guid matchLineupId, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving detailed player report for lineup {MatchLineupId} in match {MatchId}.", matchLineupId, matchId);
        var query = new GetPlayerDetailedReportQuery(matchId, matchLineupId);
        var result = await _mediator.Send(query, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Links the authorized user to a specific match and team context for tracking.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match context.</param>
    /// <param name="teamId">The unique identifier of the team context.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>HTTP 200 OK if successful.</returns>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/catch")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> CatchMatch(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        CancellationToken cancellationToken)
    {
        var userId = this.GetUserId(_auth0Settings);
        var command = new CatchMatchCommand(matchId, teamId, userId);

        await _mediator.Send(command, cancellationToken);
        return Ok();
    }

    /// <summary>
    /// Removes the tracking link between the authorized user and a match/team context.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match context.</param>
    /// <param name="teamId">The unique identifier of the team context.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>HTTP 200 OK if successful.</returns>
    [HttpDelete("{matchId:guid}/teams/{teamId:guid}/catch")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> UncatchMatch(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        CancellationToken cancellationToken)
    {
        var userId = this.GetUserId(_auth0Settings);
        var command = new UncatchMatchCommand(matchId, teamId, userId);

        await _mediator.Send(command, cancellationToken);
        return Ok();
    }

    /// <summary>
    /// Shares a tracked match with another user using their email address.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match context.</param>
    /// <param name="teamId">The unique identifier of the team context.</param>
    /// <param name="request">The request payload containing the target user's email address.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>HTTP 200 OK if the match was successfully shared.</returns>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/catch/add-user")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> AddUserToTrackedMatch(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromBody] AddUserToTrackedMatchRequest request,
        [FromServices] IValidator<AddUserToTrackedMatchRequest> validator,
        CancellationToken cancellationToken)
    {
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            return BadRequest(validationResult.ToDictionary());
        }

        var currentUserId = this.GetUserId(_auth0Settings);
        var command = request.ToCommand(matchId, teamId, currentUserId);

        await _mediator.Send(command, cancellationToken);
        return Ok();
    }

    /// <summary>
    /// Retrieves all detailed matches tracked by the authorized user.
    /// </summary>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A collection of detailed match responses tracked by the user.</returns>
    [HttpGet("catch")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    [ProducesResponseType(typeof(IEnumerable<MatchWithDetailsResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    public async Task<ActionResult<IEnumerable<MatchWithDetailsResponse>>> GetCatchedMatches(
        CancellationToken cancellationToken)
    {
        var userId = this.GetUserId(_auth0Settings);
        var query = new GetUserCatchedMatchesQuery(userId);

        var result = await _mediator.Send(query, cancellationToken);
        return Ok(result);
    }

    /// <summary>
    /// Atomically ingests and synchronizes a batch of match timeline entities (events, anchors, presences) recorded offline.
    /// </summary>
    /// <param name="id">The unique identifier of the target match context.</param>
    /// <param name="request">The batch request payload containing collections of events, anchors, and presences.</param>
    /// <param name="validator">The fluent validator instance for the batch sync request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A response payload containing collections of confirmed synchronized entity identifiers.</returns>
    /// <response code="200">Returns the collections of confirmed entity IDs.</response>
    /// <response code="400">If the request payload is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user lacks edit rights for the match, or (for non-owners) lacks Editor rights for a participating team
    /// whose time anchors are included in the batch.
    /// </response>
    /// <response code="404">If the specified match was not found.</response>
    /// <response code="409">If a business rule or database integrity constraint is violated.</response>
    /// <remarks>
    /// Time anchors are team-scoped: a non-owner may only sync anchors for teams of the match they are an Editor of.
    /// The tournament owner may sync anchors for both teams.
    /// </remarks>
    [HttpPost("{id:guid}/sync-batch")]
    [ProducesResponseType(typeof(MatchSyncBatchResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(typeof(ValidationProblemDetails), StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> SyncBatch(
        [FromRoute] Guid id,
        [FromBody] MatchSyncBatchRequest request,
        [FromServices] IValidator<MatchSyncBatchRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received request for batch synchronization for Match {MatchId}.", id);

        // 1. Explicit FluentValidation invocation inside controller layer
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation collapse occurred for MatchSyncBatchRequest payload in Match {MatchId}.", id);
            return ValidationProblem(new ValidationProblemDetails(validationResult.ToDictionary()));
        }

        // 2. Validate edit access permissions (Tournament Owner, or Team Editor of every anchor team perspective)
        var anchorTeamIds = (request.Anchors ?? []).Select(a => a.TeamId).ToList();
        var authResult = anchorTeamIds.Count == 0
            ? await ValidateMatchEditAccess(id, cancellationToken)
            : await ValidateTeamScopedEditAccess(id, anchorTeamIds, cancellationToken);
        if (authResult != null)
        {
            return authResult;
        }

        // 3. Transformation mapping conversion and mediator request dispatch routing execution
        var command = new SyncMatchBatchCommand(id, request);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    #endregion

    #region Game Events section

    // ==========================================================================================
    // Game Events section
    // ==========================================================================================

    /// <summary>
    /// Retrieves active game event definitions for the sport associated with a specific match.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A collection of event definitions allowed for the match.</returns>
    /// <response code="200">Returns the list of event definitions.</response>
    /// <response code="404">If the specified match does not exist.</response>
    [AllowAnonymous]
    [HttpGet("{matchId:guid}/event-definitions")]
    [ResponseCache(NoStore = true, Location = ResponseCacheLocation.None)]
    [ProducesResponseType(typeof(IEnumerable<EventDefinitionResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetEventDefinitionsForMatch([FromRoute] Guid matchId, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving event definitions for match {MatchId}.", matchId);

        string? userId = User.Identity?.IsAuthenticated == true ? this.GetUserId(_auth0Settings) : null;
        var result = await _mediator.Send(new GetEventDefinitionsForMatchQuery(matchId, userId), cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Retrieves the chronological timeline of all game events for a specific match.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <returns>A list of <see cref="GameEventResponse"/> representing the event timeline.</returns>
    /// <response code="200">If the event timeline was successfully retrieved.</response>
    /// <response code="404">If the match is not found.</response>
    [AllowAnonymous]
    [HttpGet("{matchId:guid}/events")]
    [ProducesResponseType(typeof(IEnumerable<GameEventResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatchEvents([FromRoute] Guid matchId)
    {
        _logger.LogInformation("Retrieving event timeline for match {MatchId}.", matchId);
        // Note: The query handler handles match existence and returns an empty list or throws if necessary.
        var result = await _mediator.Send(new GetMatchEventsTimelineQuery(matchId));
        return Ok(result);
    }

    /// <summary>
    /// Records a batch of game events for a match in the context of a specific team.
    /// Access is restricted to team editors via policy.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="requests">The collection of game event requests to be recorded.</param>
    /// <param name="validator">The validator for the create game event request.</param>
    /// <returns>A collection of <see cref="Guid"/> representing the newly created game events.</returns>
    /// <response code="201">If the game events were successfully created.</response>
    /// <response code="400">If the request payload is empty or invalid.</response>
    /// <response code="403">If the user is not authorized to create game events for this team/match.</response>
    /// <response code="404">If the match, team, or lineup is not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/events")]
    [Authorize(Policy = "TeamEditor")]
    [ProducesResponseType(typeof(IEnumerable<Guid>), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> RecordMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromBody] IEnumerable<CreateGameEventRequest> requests,
        [FromServices] IValidator<CreateGameEventRequest> validator)
    {
        var requestList = (requests ?? []).ToList();
        if (requestList.Count == 0)
        {
            return BadRequest("At least one game event request is required.");
        }

        _logger.LogInformation("Team {TeamId} is recording {Count} new events for match {MatchId}.", teamId, requestList.Count, matchId);

        // 1. Validate each request DTO
        foreach (var req in requestList)
        {
            var validationResult = await validator.ValidateAsync(req);
            if (!validationResult.IsValid)
            {
                _logger.LogWarning("Validation failed for CreateGameEventRequest for match {Id}: {Errors}.", matchId, validationResult.Errors);
                return BadRequest(validationResult.Errors);
            }
        }

        // 2. Verify lineup belonging to match and team
        foreach (var lineupId in requestList.Select(req => req.MatchLineupId).Distinct())
        {
            var lineup = await _mediator.Send(new GetMatchLineupByIdQuery(lineupId));
            if (lineup == null)
                return NotFound($"The specified lineup entry {lineupId} was not found.");

            if (lineup.MatchId != matchId || lineup.TeamId != teamId)
                return Forbid();
        }

        // 3. Map to command and execute
        var command = requestList.ToCommand(matchId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Records a batch of game events for a match as a tournament organizer.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="requests">The collection of game event requests to be recorded.</param>
    /// <param name="validator">The validator for the create game event request.</param>
    /// <returns>A collection of <see cref="Guid"/> representing the newly created game events.</returns>
    /// <response code="201">If the game events were successfully created.</response>
    /// <response code="400">If the request payload is empty or invalid.</response>
    /// <response code="403">If the user is not the owner of the tournament.</response>
    /// <response code="404">If the match or lineup is not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpPost("{matchId:guid}/events")]
    [ProducesResponseType(typeof(IEnumerable<Guid>), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> RecordMatchEvent(
        [FromRoute] Guid matchId,
        [FromBody] IEnumerable<CreateGameEventRequest> requests,
        [FromServices] IValidator<CreateGameEventRequest> validator)
    {
        var requestList = (requests ?? []).ToList();
        if (requestList.Count == 0)
        {
            return BadRequest("At least one game event request is required.");
        }

        _logger.LogInformation("Recording {Count} new events for match {MatchId} by tournament organizer.", requestList.Count, matchId);

        // 1. Validate request DTOs
        foreach (var req in requestList)
        {
            var validationResult = await validator.ValidateAsync(req);
            if (!validationResult.IsValid)
            {
                _logger.LogWarning("Validation failed for CreateGameEventRequest for match {Id}: {Errors}.", matchId, validationResult.Errors);
                return BadRequest(validationResult.Errors);
            }
        }

        // 2. Authorization check
        var accessError = await ValidateTournamentOwnership(matchId);
        if (accessError != null) return accessError;

        // 3. Verify lineup entry existence
        foreach (var lineupId in requestList.Select(req => req.MatchLineupId).Distinct())
        {
            var lineup = await _mediator.Send(new GetMatchLineupByIdQuery(lineupId));
            if (lineup == null)
            {
                _logger.LogWarning("Record event failed: MatchLineup {LineupId} not found.", lineupId);
                return NotFound($"The specified lineup entry {lineupId} was not found.");
            }
        }

        // 4. Map request to command and execute
        var command = requestList.ToCommand(matchId);
        var result = await _mediator.Send(command);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Updates an existing game event for a specific team.
    /// Access is restricted to team editors via policy.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="id">The unique identifier of the game event to update.</param>
    /// <param name="request">The request containing updated details of the game event.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <returns>A <see cref="GameEventResponse"/> representing the updated game event.</returns>
    /// <response code="200">If the game event was successfully updated.</response>
    /// <response code="400">If the request is invalid.</response>
    /// <response code="403">If the user is not authorized to update the game event.</response>
    /// <response code="404">If the game event is not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/{id:guid}")]
    [Authorize(Policy = "TeamEditor")]
    [ProducesResponseType(typeof(GameEventResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> UpdateMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromRoute] Guid id,
        [FromBody] UpdateGameEventRequest request,
        [FromServices] IValidator<UpdateGameEventRequest> validator)
    {
        _logger.LogInformation("Team {TeamId} is updating event {Id} in match {MatchId}.", teamId, id, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for UpdateGameEventRequest for event {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Verify that the team is actually a participant in this specific match
        var lineup = await _mediator.Send(new GetMatchLineupByIdQuery(request.MatchLineupId));

        if (lineup == null)
            return NotFound("The specified lineup entry was not found.");

        if (lineup.MatchId != matchId || lineup.TeamId != teamId)
            return Forbid();

        // 3. Map request to command and execute
        var command = request.ToCommand(id, matchId);
        var result = await _mediator.Send(command);

        return Ok(result);
    }

    /// <summary>
    /// Updates an existing game event as a tournament organizer.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="id">The unique identifier of the game event to update.</param>
    /// <param name="request">The request containing updated details of the game event.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <returns>A <see cref="GameEventResponse"/> representing the updated game event.</returns>
    /// <response code="200">If the game event was successfully updated.</response>
    /// <response code="400">If the request is invalid.</response>
    /// <response code="403">If the user is not authorized to update the game event.</response>
    /// <response code="404">If the game event is not found.</response>
    /// <response code="409">If there is a conflict with the current state of the resource.</response>
    [HttpPut("{matchId:guid}/events/{id:guid}")]
    [ProducesResponseType(typeof(GameEventResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> UpdateMatchEvent(
        [FromRoute] Guid matchId,
        [FromRoute] Guid id,
        [FromBody] UpdateGameEventRequest request,
        [FromServices] IValidator<UpdateGameEventRequest> validator)
    {
        _logger.LogInformation("Updating event {Id} for match {MatchId} by tournament organizer.", id, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for UpdateGameEventRequest for event {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: Validate that the current user is the owner of the tournament associated with this match
        var accessError = await ValidateTournamentOwnership(matchId);
        if (accessError != null) return accessError;

        // 3. Verify that the lineup entry exists and belongs to the correct match (additional integrity check)
        var lineup = await _mediator.Send(new GetMatchLineupByIdQuery(request.MatchLineupId));

        if (lineup == null)
        {
            _logger.LogWarning("Update failed: MatchLineup {LineupId} not found.", request.MatchLineupId);
            return NotFound($"The specified lineup entry {request.MatchLineupId} was not found.");
        }

        // 4. Map request to command and execute
        var command = request.ToCommand(id, matchId);
        var result = await _mediator.Send(command);

        return Ok(result);
    }

    /// <summary>
    /// Deletes a game event in the context of a specific team. 
    /// Validates match and team integrity before deletion.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="id">The unique identifier of the game event to delete.</param>
    /// <returns>A <see cref="IActionResult"/> representing the result of the deletion operation.</returns>
    /// <response code="204">If the deletion was successful.</response>
    /// <response code="400">If the event data is inconsistent (missing lineup entry).</response>
    /// <response code="403">If the user is not authorized to delete the game event.</response>
    /// <response code="404">If the game event or associated lineup is not found.</response>
    [HttpDelete("{matchId:guid}/teams/{teamId:guid}/events/{id:guid}")]
    [Authorize(Policy = "TeamEditor")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> DeleteMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromRoute] Guid id)
    {
        _logger.LogInformation("Team {TeamId} is attempting to delete event {Id} in match {MatchId}.", teamId, id, matchId);

        // 1. Fetch the event to verify existence and context
        var gameEvent = await _mediator.Send(new GetGameEventByIdQuery(id));
        if (gameEvent == null) return NotFound($"Game event with ID {id} not found.");

        // 2. Fetch lineup to verify match and team ownership (MatchLineupId is now Guid)
        var lineupItem = await _mediator.Send(new GetMatchLineupByIdQuery(gameEvent.MatchLineupId));

        if (lineupItem == null)
        {
            _logger.LogError("Data integrity error: Event {Id} exists but its lineup record is missing.", id);
            return BadRequest("The operation cannot be completed due to a missing lineup record.");
        }

        // 3. Security & Integrity check: Route parameters must match the database record
        if (lineupItem.MatchId != matchId || lineupItem.TeamId != teamId)
        {
            _logger.LogWarning("Unauthorized deletion attempt: Event {Id} context mismatch (Match/Team).", id);
            return Forbid();
        }

        // 4. Proceed with deletion
        await _mediator.Send(new DeleteGameEventCommand(id));

        return NoContent();
    }

    /// <summary>
    /// Triggers batch event time normalization for a match in the context of a specific team.
    /// Access is strictly restricted to team editors via security policies.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="validator">The shared fluent validator instance injected from DI.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/normalize")]
    [Authorize(Policy = "TeamEditor")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> NormalizeMatchTimeByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<NormalizeMatchTimeRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Team editor for team {TeamId} is attempting to normalize time logs for match {MatchId}.", teamId, matchId);

        // 1. Validate the incoming route parameters packed into the shared DTO
        var request = new NormalizeMatchTimeRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for NormalizeMatchTimeRequest in team normalization context for match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Access Control Invariant: Verify that the team actually participates in this specific match protocol.
        // GetMatchByIdWithDetailsQuery automatically triggers a NotFoundException via middleware if the match is missing.
        var match = await _mediator.Send(new GetMatchByIdWithDetailsQuery(matchId), cancellationToken);

        if (match.HomeTeamId != teamId && match.GuestTeamId != teamId)
        {
            _logger.LogWarning("Authorization breach: Team {TeamId} is not a participant in Match {MatchId}.", teamId, matchId);
            return Forbid();
        }

        // 3. Map to MediatR execution command payload
        var command = new NormalizeMatchTimeCommand(matchId, teamId);
        await _mediator.Send(command, cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Triggers batch event time normalization for a team's events as a tournament organizer.
    /// Access is authorized based on global tournament ownership metrics.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the target team whose events require updates.</param>
    /// <param name="validator">The shared fluent validator instance injected from DI.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/normalize-admin")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> NormalizeMatchTime(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<NormalizeMatchTimeRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Tournament organizer is executing batch match time normalization for match {MatchId} and team {TeamId}.", matchId, teamId);

        // 1. Validate the request parameters context using the same shared DTO
        var request = new NormalizeMatchTimeRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for NormalizeMatchTimeRequest in admin normalization context for match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization validation: Enforce that the user owns the tournament associated with this match
        var accessError = await ValidateTournamentOwnership(matchId);
        if (accessError != null) return accessError;

        // 3. Dispatch the task across the mediator pipelines
        var command = new NormalizeMatchTimeCommand(matchId, teamId);
        await _mediator.Send(command, cancellationToken);

        return NoContent();
    }

    #endregion

    #region Time Anchors section

    // ==========================================================================================
    // Time Anchors section
    // ==========================================================================================

    /// <summary>
    /// Retrieves the chronological timeline of anchors recorded for a specific match,
    /// optionally scoped to a single team perspective.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">
    /// Optional identifier of the team perspective (home or guest team) to filter by.
    /// When omitted, anchors of both teams are returned.
    /// </param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A collection of time anchor details.</returns>
    /// <response code="200">Returns the list of time anchors.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="404">If the match or associated entities were not found.</response>
    [AllowAnonymous]
    [HttpGet("{matchId}/anchors")]
    [ProducesResponseType(typeof(IEnumerable<TimeAnchorResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatchAnchors(
        Guid matchId,
        [FromQuery] Guid? teamId = null,
        CancellationToken cancellationToken = default)
    {
        _logger.LogInformation("Retrieving time anchors for match {MatchId} (Team filter: {TeamId}).", matchId, teamId);
        var anchors = await _mediator.Send(new GetMatchAnchorsQuery(matchId, teamId), cancellationToken);

        return Ok(anchors);
    }

    /// <summary>
    /// Retrieves a specific time anchor record by its unique identifier.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match (from route context).</param>
    /// <param name="id">The unique identifier of the time anchor.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The detailed representation of the requested time anchor.</returns>
    /// <response code="200">Returns the requested time anchor.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="404">If the time anchor or associated match was not found.</response>
    [AllowAnonymous]
    [HttpGet("{matchId}/anchors/{id}")]
    [ProducesResponseType(typeof(TimeAnchorResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetTimeAnchorById(Guid matchId, Guid id, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving time anchor {Id} for match {MatchId}.", id, matchId);
        var anchor = await _mediator.Send(new GetTimeAnchorByIdQuery(matchId, id), cancellationToken);

        return Ok(anchor);
    }

    /// <summary>
    /// Records a batch of team-scoped time anchors for a match timeline.
    /// </summary>
    /// <remarks>
    /// Allowed for the tournament owner (for both teams) or for a user holding the Editor role for every
    /// distinct participating team referenced by the anchors in the batch.
    /// </remarks>
    /// <param name="matchId">The unique identifier of the match from the route.</param>
    /// <param name="requests">The collection of time anchor requests to be recorded.</param>
    /// <param name="validator">The request validator injected from DI container.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A collection of identifiers for the newly created time anchor records.</returns>
    /// <response code="201">Returns the collection of identifiers for created time anchors.</response>
    /// <response code="400">If the request is empty or invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is not the tournament owner or an Editor of every participating team referenced by the anchors.</response>
    /// <response code="404">If the match or associated entities were not found.</response>
    /// <response code="409">If an anchor references a non-participating team, reuses an existing identifier with different parameters, or breaks the period sequence.</response>
    [HttpPost("{matchId}/anchors")]
    [ProducesResponseType(typeof(IEnumerable<Guid>), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> RecordTimeAnchor(
        Guid matchId,
        [FromBody] IEnumerable<CreateTimeAnchorRequest> requests,
        [FromServices] IValidator<CreateTimeAnchorRequest> validator,
        CancellationToken cancellationToken)
    {
        var requestList = (requests ?? []).ToList();
        if (requestList.Count == 0)
        {
            return BadRequest("At least one time anchor request is required.");
        }

        // 1. Validate each request DTO
        foreach (var req in requestList)
        {
            var validationResult = await validator.ValidateAsync(req, cancellationToken);
            if (!validationResult.IsValid)
            {
                _logger.LogWarning("Validation failed for CreateTimeAnchorRequest in match {MatchId}.", matchId);
                return BadRequest(validationResult.Errors);
            }
        }

        // 2. Access control check (Tournament Owner, or Team Editor of every anchor team perspective)
        var authResult = await ValidateTeamScopedEditAccess(matchId, requestList.Select(r => r.TeamId), cancellationToken);
        if (authResult != null) return authResult;

        // 3. Map to command and execute
        var command = requestList.ToCommand(matchId);
        var result = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Permanently removes a specific time anchor record from the match timeline.
    /// </summary>
    /// <remarks>
    /// The tournament owner may delete anchors of both teams. Other users need match edit access and the
    /// Editor role for the team perspective the anchor belongs to.
    /// </remarks>
    /// <param name="matchId">The unique identifier of the match from the route.</param>
    /// <param name="id">The unique identifier of the time anchor to remove.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>An empty response indicating successful processing.</returns>
    /// <response code="204">Indicates successful deletion of the time anchor.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user is not authorized to modify the match or the team perspective of the anchor.</response>
    /// <response code="404">If the time anchor or associated match was not found.</response>
    [HttpDelete("{matchId}/anchors/{id}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> DeleteTimeAnchor(Guid matchId, Guid id, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Attempting to delete time anchor {Id} from match {MatchId}.", id, matchId);

        // Verify user authorization rules (including the anchor's team perspective) before destructive changes
        var authResult = await ValidateTimeAnchorDeleteAccess(matchId, id, cancellationToken);
        if (authResult != null) return authResult;

        // Note: The handler for DeleteTimeAnchorCommand handles existence check and throws NotFoundException if anchor is missing,
        // pass both matchId and id to the command
        await _mediator.Send(new DeleteTimeAnchorCommand(matchId, id), cancellationToken);

        return NoContent();
    }

    #endregion

    #region Player Presences section

    // ==========================================================================================
    // Player Presences section
    // ==========================================================================================

    /// <summary>
    /// Executes a player substitution during a specific match period.
    /// Closes the session for the outgoing player and opens a session for the incoming player identically in time.
    /// </summary>
    /// <param name="matchId">The unique identity reference key of the target match extracted from the route path context.</param>
    /// <param name="request">The incoming data transfer object payload containing period numbers and lineup references data structures.</param>
    /// <param name="validator">The fluent validator service instance injected directly via method services to manage request structural integrity checks.</param>
    /// <param name="cancellationToken">A secure execution propagation token designed for watching asynchronous task cancellation requests states.</param>
    /// <returns>An HTTP action result containing the unique identifier database value of the newly recorded incoming player session asset.</returns>
    [HttpPost("{matchId}/substitutions")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> SubstitutePlayer(
        [FromRoute] Guid matchId,
        [FromBody] SubstitutePlayerRequest request,
        [FromServices] IValidator<SubstitutePlayerRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received request to substitute players in Match {MatchId}, Period {Period}.", matchId, request.PeriodNumber);

        // 1. Explicit FluentValidation invocation inside controller layer via injected method service parameter
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation collapse occurred for SubstitutePlayerRequest payload in Match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Strict match-level domain edit scope access privilege validation check
        var authResult = await ValidateMatchEditAccess(matchId, cancellationToken);
        if (authResult != null)
        {
            return authResult;
        }

        // 3. Transformation mapping conversion invocation and mediator request dispatch routing execution sequence
        var command = request.ToCommand(matchId);
        var presenceId = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, presenceId);
    }

    /// <summary>
    /// Bulk initializes active presence tracking timelines for an explicit array configuration of players starting a specific match period section.
    /// </summary>
    /// <param name="matchId">The unique identity reference key of the target match extracted from the route path context.</param>
    /// <param name="request">The incoming data transfer object payload containing period markers and distinct starting lineup identifier elements collections.</param>
    /// <param name="validator">The fluent validator service instance injected directly via method services to manage initialization request structural integrity checks.</param>
    /// <param name="cancellationToken">A secure execution propagation token designed for watching asynchronous task cancellation requests states.</param>
    /// <returns>An HTTP 204 No Content success state response tracking correct operational transactional completions flags.</returns>
    [HttpPost("{matchId}/presence/initialize")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> InitializePeriodPresence(
        [FromRoute] Guid matchId,
        [FromBody] InitializePresenceRequest request,
        [FromServices] IValidator<InitializePresenceRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received request to initialize period presence log arrays for Match {MatchId}, Period {Period}.", matchId, request.PeriodNumber);

        // 1. Explicit FluentValidation invocation inside controller layer via injected method service parameter
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation collapse occurred for InitializePresenceRequest payload in Match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Strict match-level domain edit scope access privilege validation check
        var authResult = await ValidateMatchEditAccess(matchId, cancellationToken);
        if (authResult != null)
        {
            return authResult;
        }

        // 3. Transformation mapping conversion invocation and mediator request dispatch routing execution sequence
        var command = request.ToCommand(matchId);
        await _mediator.Send(command, cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Explicitly closes active player presence sessions for a specified selection of lineup items in a completed period.
    /// </summary>
    /// <param name="matchId">The unique identifier of the target match extracted from the route.</param>
    /// <param name="request">The incoming data transfer object payload containing period number, target lineup IDs, and timeout timestamp.</param>
    /// <param name="validator">The fluent validator instance injected for request structural integrity checks.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>An HTTP 204 No Content success response on completion.</returns>
    /// <response code="204">If active presences were successfully terminated.</response>
    /// <response code="400">If the request payload is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user lacks edit rights for the match.</response>
    /// <response code="404">If the match was not found.</response>
    /// <response code="409">If a business rule is violated (e.g., TimeOut is earlier than active session TimeIn).</response>
    [HttpPut("{matchId}/presence/terminate")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> TerminatePeriodPresence(
        [FromRoute] Guid matchId,
        [FromBody] TerminatePresenceRequest request,
        [FromServices] IValidator<TerminatePresenceRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received request to terminate period presence for Match {MatchId}, Period {Period}.", matchId, request.PeriodNumber);

        // 1. Validate request payload
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for TerminatePresenceRequest in Match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Validate edit access permissions
        var authResult = await ValidateMatchEditAccess(matchId, cancellationToken);
        if (authResult != null)
        {
            return authResult;
        }

        // 3. Map to command and send via Mediator
        var command = request.ToCommand(matchId);
        await _mediator.Send(command, cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Retrieves the complete chronological historical tracking sequence list data structure of all player presences and substitutions log entries logged against a match.
    /// </summary>
    /// <param name="matchId">The unique identity reference key of the target match extracted from the route path context.</param>
    /// <param name="cancellationToken">A secure execution propagation token designed for watching asynchronous task cancellation requests states.</param>
    /// <returns>An HTTP action response wrapper holding a structured collection sequence stream array of player presence data objects entities.</returns>
    [AllowAnonymous]
    [HttpGet("{matchId}/presence")]
    [ProducesResponseType(typeof(IEnumerable<PlayerPresenceResponse>), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatchPresence(
        [FromRoute] Guid matchId,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received HTTP GET data query request to fetch player presence logs timeline history tracking details for Match {MatchId}.", matchId);

        var query = new GetMatchPresenceQuery(matchId);
        var response = await _mediator.Send(query, cancellationToken);

        return Ok(response);
    }

    /// <summary>
    /// Calculates the clean and dirty play time performance analytics for players of a specific team in a match.
    /// Accessible only by users holding the TeamEditor policy.
    /// </summary>
    /// <param name="matchId">The unique identifier of the targeted match.</param>
    /// <param name="teamId">The unique identifier of the team whose player analytics are being calculated.</param>
    /// <param name="validator">The FluentValidation instance injected from services to verify parameters.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests during processing.</param>
    /// <returns>An <see cref="IActionResult"/> wrapping the collection of calculated player time-in-match metrics.</returns>
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/presence/calculate")]
    [Authorize(Policy = "TeamEditor")]
    [ProducesResponseType(StatusCodes.Status200OK, Type = typeof(IEnumerable<PlayerTimeInMatchResponse>))]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetPlayersTimeInMatchByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<PlayerTimeInMatchRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Initiating team-level player time-in-match calculation for Match: {MatchId}, Team: {TeamId}.", matchId, teamId);

        // 1. Instantiate the request record and execute FluentValidation boundary checks
        var request = new PlayerTimeInMatchRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for team-level player analytics request in Match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Dispatch query to validate tenancy and boundaries (Throws NotFoundException internally if missing)
        var match = await _mediator.Send(new GetMatchByIdWithDetailsQuery(matchId), cancellationToken);

        // 3. Enforce boundary rules: teamId must belong to either Home or Guest team of the match context
        if (teamId != match.HomeTeamId && teamId != match.GuestTeamId)
        {
            _logger.LogWarning("Access denied: Team {TeamId} does not belong to Match {MatchId} context boundaries.", teamId, matchId);
            return Forbid();
        }

        // 4. Dispatch the core performance analytics query pipeline
        var analyticsResult = await _mediator.Send(new GetPlayersTimeInMatchQuery(matchId, teamId), cancellationToken);

        return Ok(analyticsResult);
    }

    /// <summary>
    /// Calculates the clean and dirty play time performance analytics for tournament administrators.
    /// Protected via centralized tournament ownership routine verification blocks.
    /// </summary>
    /// <param name="matchId">The unique identifier of the targeted match.</param>
    /// <param name="teamId">The unique identifier of the team whose player analytics are being calculated.</param>
    /// <param name="validator">The FluentValidation instance injected from services to verify parameters.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests during processing.</param>
    /// <returns>An <see cref="IActionResult"/> wrapping the collection of calculated player time-in-match metrics.</returns>
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/presence/calculate-admin")]
    [ProducesResponseType(StatusCodes.Status200OK, Type = typeof(IEnumerable<PlayerTimeInMatchResponse>))]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetPlayersTimeInMatch(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<PlayerTimeInMatchRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Initiating admin-level player time-in-match calculation for Match: {MatchId}, Team: {TeamId}.", matchId, teamId);

        // 1. Instantiate the request record and execute FluentValidation boundary checks
        var request = new PlayerTimeInMatchRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for admin-level player analytics request in Match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Execute administrative tournament ownership validation routine block (fixed signature)
        var validationResultBlock = await ValidateTournamentOwnership(matchId);
        if (validationResultBlock != null)
        {
            return validationResultBlock;
        }

        // 3. Dispatch the identical core performance analytics query pipeline
        var analyticsResult = await _mediator.Send(new GetPlayersTimeInMatchQuery(matchId, teamId), cancellationToken);

        return Ok(analyticsResult);
    }

    #endregion

    #region Helper Methods

    /// <summary>
    /// Validates if the current user is the owner of the tournament associated with the given match.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <returns>A <see cref="IActionResult"/> representing the error (NotFound or Forbid), or null if validation passes.</returns>
    private async Task<IActionResult?> ValidateTournamentOwnership(Guid matchId)
    {
        // The handler for GetMatchByIdWithDetailsQuery handles match existence check.
        // Note: The handler throws NotFoundException if match is missing,
        // which is handled by global middleware.
        var match = await _mediator.Send(new GetMatchByIdWithDetailsQuery(matchId));

        var tournament = await _mediator.Send(new GetTournamentByIdQuery(match.TournamentId));
        if (tournament == null)
        {
            _logger.LogWarning("Validation failed: Associated tournament for match {MatchId} not found.", matchId);
            return NotFound("Associated tournament not found.");
        }

        string userId = this.GetUserId(_auth0Settings);
        if (tournament.OwnerId != userId)
        {
            _logger.LogWarning("User {UserId} is not authorized to modify match {MatchId}.", userId, matchId);
            return Forbid();
        }

        return null;
    }

    /// <summary>
    /// Validates if the current user has permission to modify the match data.
    /// Authorized roles: Tournament Owner OR Team Editors for either of the competing teams.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A <see cref="IActionResult"/> representing the error (NotFound or Forbid), or null if validation passes.</returns>
    private async Task<IActionResult?> ValidateMatchEditAccess(Guid matchId, CancellationToken cancellationToken = default)
    {
        var (context, error) = await ResolveMatchAccessContext(matchId, cancellationToken);
        if (context == null)
        {
            return error;
        }

        if (context.IsTournamentOwner || await HasAnyTeamEditorAccess(context, cancellationToken))
        {
            return null; // Access Granted
        }

        _logger.LogWarning("User {UserId} is not authorized to modify match {MatchId}.", context.UserId, matchId);
        return Forbid();
    }

    /// <summary>
    /// Validates team-scoped edit access for a set of team perspectives (e.g., the teams referenced by time anchors).
    /// Authorized: Tournament Owner, OR a user holding the Editor role for every distinct team, each of which
    /// must participate in the match.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamIds">The team perspectives the user intends to modify.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A <see cref="IActionResult"/> representing the error (NotFound or Forbid), or null if validation passes.</returns>
    private async Task<IActionResult?> ValidateTeamScopedEditAccess(
        Guid matchId,
        IEnumerable<Guid> teamIds,
        CancellationToken cancellationToken = default)
    {
        var (context, error) = await ResolveMatchAccessContext(matchId, cancellationToken);
        if (context == null)
        {
            return error;
        }

        if (context.IsTournamentOwner)
        {
            return null; // Tournament owner may modify both team perspectives
        }

        foreach (var teamId in teamIds.Distinct())
        {
            if (!await IsParticipatingTeamEditor(context, teamId, cancellationToken))
            {
                _logger.LogWarning("User {UserId} is not authorized to modify team {TeamId} data in match {MatchId}.", context.UserId, teamId, matchId);
                return Forbid();
            }
        }

        return null;
    }

    /// <summary>
    /// Validates whether the current user may delete the specified time anchor.
    /// Authorized: Tournament Owner, OR a user with match edit access who holds the Editor role for the anchor's team.
    /// Match-level access is verified before the anchor lookup so unauthorized callers cannot probe anchor existence.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="anchorId">The unique identifier of the time anchor.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A <see cref="IActionResult"/> representing the error (NotFound or Forbid), or null if validation passes.</returns>
    private async Task<IActionResult?> ValidateTimeAnchorDeleteAccess(Guid matchId, Guid anchorId, CancellationToken cancellationToken)
    {
        var (context, error) = await ResolveMatchAccessContext(matchId, cancellationToken);
        if (context == null)
        {
            return error;
        }

        if (context.IsTournamentOwner)
        {
            return null;
        }

        if (!await HasAnyTeamEditorAccess(context, cancellationToken))
        {
            _logger.LogWarning("User {UserId} is not authorized to modify match {MatchId}.", context.UserId, matchId);
            return Forbid();
        }

        // Throws NotFoundException (404 via middleware) when the anchor is missing or belongs to another match
        var anchor = await _mediator.Send(new GetTimeAnchorByIdQuery(matchId, anchorId), cancellationToken);
        if (!await IsParticipatingTeamEditor(context, anchor.TeamId, cancellationToken))
        {
            _logger.LogWarning("User {UserId} is not authorized to delete anchor {AnchorId} of team {TeamId} in match {MatchId}.", context.UserId, anchorId, anchor.TeamId, matchId);
            return Forbid();
        }

        return null;
    }

    /// <summary>
    /// Resolves the match, the current user and tournament ownership needed for access checks.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The resolved access context, or an error result (NotFound) when the tournament is missing.</returns>
    private async Task<(MatchAccessContext? Context, IActionResult? Error)> ResolveMatchAccessContext(
        Guid matchId,
        CancellationToken cancellationToken)
    {
        // Throws NotFoundException (404 via middleware) when the match is missing
        var match = await _mediator.Send(new GetMatchByIdWithDetailsQuery(matchId), cancellationToken);

        var tournament = await _mediator.Send(new GetTournamentByIdQuery(match.TournamentId), cancellationToken);
        if (tournament == null)
        {
            _logger.LogWarning("Validation failed: Associated tournament for match {MatchId} not found.", matchId);
            return (null, NotFound("Associated tournament not found."));
        }

        string userId = this.GetUserId(_auth0Settings);
        return (new MatchAccessContext(match, userId, tournament.OwnerId == userId), null);
    }

    /// <summary>
    /// Determines whether the current user holds the Editor role for either competing team of the match.
    /// </summary>
    private async Task<bool> HasAnyTeamEditorAccess(MatchAccessContext context, CancellationToken cancellationToken)
        => await IsParticipatingTeamEditor(context, context.Match.HomeTeamId, cancellationToken)
           || await IsParticipatingTeamEditor(context, context.Match.GuestTeamId, cancellationToken);

    /// <summary>
    /// Determines whether the team participates in the match and the current user holds the Editor role for it.
    /// </summary>
    private async Task<bool> IsParticipatingTeamEditor(MatchAccessContext context, Guid teamId, CancellationToken cancellationToken)
    {
        if (teamId != context.Match.HomeTeamId && teamId != context.Match.GuestTeamId)
        {
            return false;
        }

        return await _accessService.HasAccessAsync(
            context.UserId,
            AppRole.Editor,
            TargetScope.Team,
            teamId,
            cancellationToken);
    }

    /// <summary>
    /// Access-check context: the match, the current user and whether that user owns the match tournament.
    /// </summary>
    /// <param name="Match">The match details.</param>
    /// <param name="UserId">The identifier of the current user.</param>
    /// <param name="IsTournamentOwner">Whether the current user owns the tournament of the match.</param>
    private sealed record MatchAccessContext(MatchWithDetailsResponse Match, string UserId, bool IsTournamentOwner);

    /// <summary>
    /// Validates whether the specified team is a participant in the match.
    /// </summary>
    private async Task<IActionResult?> ValidateTeamParticipation(Guid matchId, Guid teamId, CancellationToken cancellationToken = default)
    {
        var match = await _mediator.Send(new GetMatchByIdWithDetailsQuery(matchId), cancellationToken);
        if (match.HomeTeamId != teamId && match.GuestTeamId != teamId)
        {
            _logger.LogWarning("Access denied: Team {TeamId} is not part of Match {MatchId}.", teamId, matchId);
            return BadRequest("The specified team is not a participant in this match.");
        }

        return null;
    }

    #endregion
}