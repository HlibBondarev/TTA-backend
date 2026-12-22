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
using TTA.BusinessLogic.Services.Api;
using TTA.Common.Exceptions;
using TTA.WebAPI.Authorization;
using TTA.WebAPI.Extensions;
using Match = TTA.DataAccess.Models.Match;

namespace TTA.WebAPI.Controllers;

/// <summary>
/// Controller for managing specific match operations and results.
/// </summary>
/// <remarks>
/// Initializes a new instance of the <see cref="MatchesController"/> class.
/// Every match mutation (lineups, results, events, anchors, presences, normalization, sync) and <c>CatchMatch</c>
/// require match management rights: the tournament owner for official tournaments, the match creator for JIT Quick Matches,
/// or a Global Admin. Team-scoped policies (such as <c>TeamEditor</c>) do not grant match write access.
/// <c>PublishMatchStudio</c> is stricter and requires a Global Admin.
/// <c>UncatchMatch</c> and <c>AddUserToTrackedMatch</c> (Share) keep their tracking-based rules: a user may only remove
/// their own tracking link, and only a user already tracking the match/team may share it.
/// </remarks>
/// <param name="mediator">The mediator instance for dispatching commands and queries.</param>
/// <param name="matchAccessService">Service enforcing match management permissions.</param>
/// <param name="logger">The logger instance for diagnostic information.</param>
/// <param name="auth0Settings">The settings for Auth0 authentication.</param>
[Authorize]
[ApiController]
[Route("api/[controller]")]
public class MatchesController(
    IMediator mediator,
    IMatchAccessService matchAccessService,
    ILogger<MatchesController> logger,
    Auth0Settings auth0Settings) : ControllerBase
{
    private readonly IMediator _mediator = mediator;
    private readonly IMatchAccessService _matchAccessService = matchAccessService;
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
    /// Retrieves the sport-agnostic match studio snapshot covering both teams of a match: match context (including the review
    /// video location), teams, sport, the actual sport configuration, both lineups and the system-level event definitions.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="validator">The validator for the snapshot query.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The match studio snapshot; the lineup of a team without lineup entries is an empty collection.</returns>
    /// <response code="200">Returns the match studio snapshot.</response>
    /// <response code="400">If the match identifier is empty.</response>
    /// <response code="401">If the caller is not authenticated, or presents an invalid <c>X-Internal-Api-Key</c> header without a user token.</response>
    /// <response code="403">If the authenticated user is not a Global Admin, or presents an invalid <c>X-Internal-Api-Key</c> header.</response>
    /// <response code="404">If the match was not found.</response>
    /// <remarks>
    /// Accepts either the internal API key in the <c>X-Internal-Api-Key</c> header or the token of a Global Admin.
    /// When the header is present it is the only credential considered: an invalid key is rejected even for a Global Admin.
    /// </remarks>
    [Authorize(Policy = AuthorizationPolicies.StudioSnapshot)]
    [HttpGet("{matchId:guid}/studio-snapshot")]
    [ProducesResponseType(typeof(MatchStudioSnapshotResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> GetMatchStudioSnapshot(
        [FromRoute] Guid matchId,
        [FromServices] IValidator<GetMatchStudioSnapshotQuery> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Retrieving studio snapshot for match {MatchId}.", matchId);

        var query = new GetMatchStudioSnapshotQuery(matchId);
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
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The unique identifier of the added player in the match lineup.</returns>
    /// <response code="200">Returns the ID of the added player in the match lineup.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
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
        [FromServices] IValidator<AddPlayerToMatchLineupRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing AddPlayerToLineup action for adding player {PlayerRosterId} to match {MatchId}.",
            playerRosterId, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid) return BadRequest(validationResult.Errors);

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Map request to command and execute
        var command = request.ToCommand(matchId, playerRosterId);

        // Note: The handler for AddPlayerToMatchLineupCommand handles match and player existence checks
        var result = await _mediator.Send(command, cancellationToken);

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
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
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

        // Authorization: the current user must be allowed to modify the match
        var match = await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // Verify that the team is actually a participant in this specific match (reuses the authorized match)
        var participationError = ValidateTeamParticipation(match, teamId);
        if (participationError != null) return participationError;

        // Map the request DTO to the business logic command
        var command = request.ToCommand(matchId, teamId);

        // Execute the command via Mediator
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Copies selected players to the match lineup in the context of a specific team.
    /// Requires match management rights; team-scoped policies (such as <c>TeamEditor</c>) are not sufficient.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="request">The request body containing selected player roster IDs.</param>
    /// <returns>The number of players successfully added to the match lineup.</returns>
    /// <response code="200">Returns the count of players added.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the request is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match or team is not found.</response>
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
        _logger.LogInformation("Team-scoped copy of {Count} players requested for Team {TeamId} in Match {MatchId}.",
            request.PlayerRosterIds.Count(), teamId, matchId);

        // Authorization: the current user must be allowed to modify the match
        var match = await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // Verify that the team is actually a participant in this specific match (reuses the authorized match)
        var participationError = ValidateTeamParticipation(match, teamId);
        if (participationError != null) return participationError;

        // Map the request DTO to the business logic command
        var command = request.ToCommand(matchId, teamId);

        // Execute the command via Mediator
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Records the score and conditions for an existing match, and optionally the location of its review video
    /// (the stored location is kept when the request omits it).
    /// Access is allowed for the tournament owner, the Quick Match creator or a Global Admin.
    /// </summary>
    /// <param name="id">The unique identifier of the match.</param>
    /// <param name="request">The request containing scores, weather conditions and the optional review video location.</param>
    /// <param name="validator">The validator for the record result request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The unique identifier of the updated match.</returns>
    /// <response code="200">Returns the ID of the updated match.</response>
    /// <response code="400">If the request data is invalid or validation fails.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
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
        [FromServices] IValidator<RecordMatchResultRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Executing RecordResult action for match {Id}.", id);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request, cancellationToken);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for RecordMatchResultRequest {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(id, cancellationToken);

        // 3. Map request to command and execute
        var command = request.ToCommand(id);
        var result = await _mediator.Send(command, cancellationToken);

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
    /// Only users allowed to modify the match may catch it (the tournament owner, the Quick Match creator or a Global Admin);
    /// other users can receive a tracking link only through sharing.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match context.</param>
    /// <param name="teamId">The unique identifier of the team context.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>HTTP 200 OK if successful.</returns>
    /// <response code="200">If the match is tracked by the user.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match was not found.</response>
    /// <response code="409">If the team does not participate in the match.</response>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/catch")]
    [ProducesResponseType(StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> CatchMatch(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        CancellationToken cancellationToken)
    {
        var userId = this.GetUserId(_auth0Settings);

        // Authorization: catching a match is a management operation (prevents tracking foreign matches)
        await _matchAccessService.EnsureCanManageMatchAsync(userId, matchId, cancellationToken);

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
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the specified match was not found.</response>
    /// <response code="409">If a business rule or database integrity constraint is violated.</response>
    /// <remarks>
    /// Time anchors are team-scoped: every anchor must reference a team participating in the match.
    /// Users allowed to modify the match may sync anchors for both teams.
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(id, cancellationToken);

        // 3. Transformation mapping conversion and mediator request dispatch routing execution
        var command = new SyncMatchBatchCommand(id, request);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Atomically publishes the reviewed match studio timeline of one or both teams: replaces their stored events, anchors and
    /// presences, updates the match metadata and recalculates the clean time of the published teams.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="request">The published teams, their complete timeline and the optional match metadata.</param>
    /// <param name="validator">The validator for the publish request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifiers of the published entities and the match metadata stored after the publish.</returns>
    /// <response code="200">Returns the publish summary.</response>
    /// <response code="400">If the request payload is invalid.</response>
    /// <response code="401">If the user is not authenticated (the internal API key does not grant access).</response>
    /// <response code="403">If the user is not a Global Admin.</response>
    /// <response code="404">If the match was not found.</response>
    /// <response code="409">If a business rule or database integrity constraint is violated; the stored data is left unchanged.</response>
    /// <remarks>
    /// The operation is idempotent: publishing the same payload again produces the same stored timeline.
    /// The timeline of a participating team that is not listed in <c>teamIds</c> is left untouched, and omitted scores,
    /// temperature and review video location keep their stored values.
    /// </remarks>
    [Authorize(Policy = AuthorizationPolicies.GlobalAdmin)]
    [HttpPost("{matchId:guid}/studio-publish")]
    [ProducesResponseType(typeof(PublishMatchStudioResponse), StatusCodes.Status200OK)]
    [ProducesResponseType(typeof(ValidationProblemDetails), StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> PublishMatchStudio(
        [FromRoute] Guid matchId,
        [FromBody] PublishMatchStudioRequest request,
        [FromServices] IValidator<PublishMatchStudioRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Received studio publish request for match {MatchId}.", matchId);

        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for the studio publish request of match {MatchId}.", matchId);
            return ValidationProblem(new ValidationProblemDetails(validationResult.ToDictionary()));
        }

        var result = await _mediator.Send(new PublishMatchStudioCommand(matchId, request), cancellationToken);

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
    /// Requires match management rights; every lineup entry must belong to the match and to the team.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="requests">The collection of game event requests to be recorded.</param>
    /// <param name="validator">The validator for the create game event request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A collection of <see cref="Guid"/> representing the newly created game events.</returns>
    /// <response code="201">If the game events were successfully created.</response>
    /// <response code="400">If the request payload is empty or invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may),
    /// or a lineup entry of this match belongs to another team.
    /// </response>
    /// <response code="404">If the match, team, or lineup is not found.</response>
    /// <response code="409">
    /// If a lineup entry belongs to another match, or there is a conflict with the current state of the resource
    /// (for example, a reused event ID of another match or team).
    /// </response>
    [HttpPost("{matchId:guid}/teams/{teamId:guid}/events")]
    [ProducesResponseType(typeof(IEnumerable<Guid>), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> RecordMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromBody] IEnumerable<CreateGameEventRequest> requests,
        [FromServices] IValidator<CreateGameEventRequest> validator,
        CancellationToken cancellationToken)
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
            var validationResult = await validator.ValidateAsync(req, cancellationToken);
            if (!validationResult.IsValid)
            {
                _logger.LogWarning("Validation failed for CreateGameEventRequest for match {Id}: {Errors}.", matchId, validationResult.Errors);
                return BadRequest(validationResult.Errors);
            }
        }

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Verify lineup belonging to match (409, consistent with the match-wide route) and to the team (403).
        // GetMatchLineupByIdQuery throws NotFoundException when the lineup is missing.
        foreach (var lineupId in requestList.Select(req => req.MatchLineupId).Distinct())
        {
            var lineup = await _mediator.Send(new GetMatchLineupByIdQuery(lineupId), cancellationToken);
            if (lineup.MatchId != matchId)
            {
                _logger.LogWarning("Lineup {LineupId} does not belong to Match {MatchId}.", lineupId, matchId);
                return Conflict("The specified player is not registered in this match's protocol.");
            }

            if (lineup.TeamId != teamId)
            {
                _logger.LogWarning("Lineup {LineupId} does not belong to Team {TeamId} in Match {MatchId}.", lineupId, teamId, matchId);
                return Forbid();
            }
        }

        // 4. Map to command (team-scoped: the database also enforces the team scope atomically) and execute
        var command = requestList.ToCommand(matchId, teamId);
        var result = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Records a batch of game events for a match as a match manager (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="requests">The collection of game event requests to be recorded.</param>
    /// <param name="validator">The validator for the create game event request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A collection of <see cref="Guid"/> representing the newly created game events.</returns>
    /// <response code="201">If the game events were successfully created.</response>
    /// <response code="400">If the request payload is empty or invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match or lineup is not found.</response>
    /// <response code="409">
    /// If a lineup entry belongs to another match, an event ID of another match is reused, or another conflict occurs.
    /// </response>
    [HttpPost("{matchId:guid}/events")]
    [ProducesResponseType(typeof(IEnumerable<Guid>), StatusCodes.Status201Created)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> RecordMatchEvent(
        [FromRoute] Guid matchId,
        [FromBody] IEnumerable<CreateGameEventRequest> requests,
        [FromServices] IValidator<CreateGameEventRequest> validator,
        CancellationToken cancellationToken)
    {
        var requestList = (requests ?? []).ToList();
        if (requestList.Count == 0)
        {
            return BadRequest("At least one game event request is required.");
        }

        _logger.LogInformation("Recording {Count} new events for match {MatchId} by match manager.", requestList.Count, matchId);

        // 1. Validate request DTOs
        foreach (var req in requestList)
        {
            var validationResult = await validator.ValidateAsync(req, cancellationToken);
            if (!validationResult.IsValid)
            {
                _logger.LogWarning("Validation failed for CreateGameEventRequest for match {Id}: {Errors}.", matchId, validationResult.Errors);
                return BadRequest(validationResult.Errors);
            }
        }

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Map request to command and execute
        // Note: The handler verifies that every lineup entry exists (404) and belongs to this match (409)
        var command = requestList.ToCommand(matchId);
        var result = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Updates an existing game event for a specific team.
    /// Requires match management rights; both the event's current lineup entry and the new lineup entry
    /// must belong to the match and to the team.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="id">The unique identifier of the game event to update.</param>
    /// <param name="request">The request containing updated details of the game event.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifier of the updated game event.</returns>
    /// <response code="200">If the game event was successfully updated.</response>
    /// <response code="400">If the request is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may),
    /// or the existing event or the new lineup entry belongs to another team.
    /// </response>
    /// <response code="404">If the game event or the lineup entry is not found.</response>
    /// <response code="409">If the game event or the lineup entry belongs to another match, or another conflict occurs.</response>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/{id:guid}")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> UpdateMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromRoute] Guid id,
        [FromBody] UpdateGameEventRequest request,
        [FromServices] IValidator<UpdateGameEventRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Team {TeamId} is updating event {Id} in match {MatchId}.", teamId, id, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request, cancellationToken);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for UpdateGameEventRequest for event {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization first, so unauthorized callers always get 403 and cannot probe events or lineups
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Map request to a team-scoped command and execute.
        // Note: The handler verifies that both the event's original lineup entry and the new lineup entry
        // belong to this match (409) and to this team (403).
        var command = request.ToCommand(id, matchId, teamId);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Updates an existing game event as a match manager (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="id">The unique identifier of the game event to update.</param>
    /// <param name="request">The request containing updated details of the game event.</param>
    /// <param name="validator">The validator for the update request.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifier of the updated game event.</returns>
    /// <response code="200">If the game event was successfully updated.</response>
    /// <response code="400">If the request is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the game event or the lineup entry is not found.</response>
    /// <response code="409">If the game event or the lineup entry belongs to another match, or another conflict occurs.</response>
    [HttpPut("{matchId:guid}/events/{id:guid}")]
    [ProducesResponseType(typeof(Guid), StatusCodes.Status200OK)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> UpdateMatchEvent(
        [FromRoute] Guid matchId,
        [FromRoute] Guid id,
        [FromBody] UpdateGameEventRequest request,
        [FromServices] IValidator<UpdateGameEventRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Updating event {Id} for match {MatchId} by match manager.", id, matchId);

        // 1. Validate the request DTO
        var validationResult = await validator.ValidateAsync(request, cancellationToken);

        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for UpdateGameEventRequest for event {Id}: {Errors}.", id, validationResult.Errors);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Map request to command and execute
        // Note: The handler verifies that both the event's original lineup entry and the new lineup entry belong to this match
        var command = request.ToCommand(id, matchId);
        var result = await _mediator.Send(command, cancellationToken);

        return Ok(result);
    }

    /// <summary>
    /// Deletes a game event in the context of a specific team. 
    /// Requires match management rights and validates match and team integrity before deletion.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="id">The unique identifier of the game event to delete.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A <see cref="IActionResult"/> representing the result of the deletion operation.</returns>
    /// <response code="204">If the deletion was successful.</response>
    /// <response code="400">If the event data is inconsistent (missing lineup entry).</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may),
    /// or the event belongs to another match or team.
    /// </response>
    /// <response code="404">If the game event or associated lineup is not found.</response>
    [HttpDelete("{matchId:guid}/teams/{teamId:guid}/events/{id:guid}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> DeleteMatchEventByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromRoute] Guid id,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Team {TeamId} is attempting to delete event {Id} in match {MatchId}.", teamId, id, matchId);

        // 1. Authorization first, so unauthorized callers always get 403 and cannot probe events
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 2. Fetch the event to verify existence and context
        var gameEvent = await _mediator.Send(new GetGameEventByIdQuery(id), cancellationToken);
        if (gameEvent == null) return NotFound($"Game event with ID {id} not found.");

        // 3. Fetch lineup to verify match and team ownership (MatchLineupId is now Guid)
        var lineupItem = await _mediator.Send(new GetMatchLineupByIdQuery(gameEvent.MatchLineupId), cancellationToken);

        if (lineupItem == null)
        {
            _logger.LogError("Data integrity error: Event {Id} exists but its lineup record is missing.", id);
            return BadRequest("The operation cannot be completed due to a missing lineup record.");
        }

        // 4. Security & Integrity check: Route parameters must match the database record
        if (lineupItem.MatchId != matchId || lineupItem.TeamId != teamId)
        {
            _logger.LogWarning("Unauthorized deletion attempt: Event {Id} context mismatch (Match/Team).", id);
            return Forbid();
        }

        // 5. Proceed with deletion
        await _mediator.Send(new DeleteGameEventCommand(id), cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Triggers batch event time normalization for a match in the context of a specific team.
    /// Events with protocol-locked clean time are never changed; the remaining events are interpolated around them.
    /// Requires match management rights (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <param name="validator">The shared fluent validator instance injected from DI.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <response code="204">If the events were normalized.</response>
    /// <response code="400">If the route parameters are invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may),
    /// or the team does not participate in the match.
    /// </response>
    /// <response code="404">If the match was not found.</response>
    /// <response code="409">If the timeline cannot be normalized.</response>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/normalize")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> NormalizeMatchTimeByTeam(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<NormalizeMatchTimeRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Normalizing time logs for team {TeamId} in match {MatchId}.", teamId, matchId);

        // 1. Validate the incoming route parameters packed into the shared DTO
        var request = new NormalizeMatchTimeRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for NormalizeMatchTimeRequest in team normalization context for match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: the current user must be allowed to modify the match (NotFoundException if it is missing)
        var match = await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Access Control Invariant: Verify that the team actually participates in this specific match protocol
        if (!IsTeamParticipant(match, teamId))
        {
            _logger.LogWarning("Authorization breach: Team {TeamId} is not a participant in Match {MatchId}.", teamId, matchId);
            return Forbid();
        }

        // 4. Map to MediatR execution command payload
        var command = new NormalizeMatchTimeCommand(matchId, teamId);
        await _mediator.Send(command, cancellationToken);

        return NoContent();
    }

    /// <summary>
    /// Triggers batch event time normalization for a team's events as a match manager.
    /// Requires match management rights (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="teamId">The unique identifier of the target team whose events require updates.</param>
    /// <param name="validator">The shared fluent validator instance injected from DI.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <response code="204">If the events were normalized.</response>
    /// <response code="400">If the route parameters are invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match was not found.</response>
    /// <response code="409">If the timeline cannot be normalized.</response>
    [HttpPut("{matchId:guid}/teams/{teamId:guid}/events/normalize-admin")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    [ProducesResponseType(StatusCodes.Status409Conflict)]
    public async Task<IActionResult> NormalizeMatchTime(
        [FromRoute] Guid matchId,
        [FromRoute] Guid teamId,
        [FromServices] IValidator<NormalizeMatchTimeRequest> validator,
        CancellationToken cancellationToken)
    {
        _logger.LogInformation("Match manager is executing batch match time normalization for match {MatchId} and team {TeamId}.", matchId, teamId);

        // 1. Validate the request parameters context using the same shared DTO
        var request = new NormalizeMatchTimeRequest(matchId, teamId);
        var validationResult = await validator.ValidateAsync(request, cancellationToken);
        if (!validationResult.IsValid)
        {
            _logger.LogWarning("Validation failed for NormalizeMatchTimeRequest in admin normalization context for match {MatchId}.", matchId);
            return BadRequest(validationResult.Errors);
        }

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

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
    /// Allowed for users who may modify the match (tournament owner, Quick Match creator or Global Admin), for both teams.
    /// Every anchor must reference a team participating in the match.
    /// </remarks>
    /// <param name="matchId">The unique identifier of the match from the route.</param>
    /// <param name="requests">The collection of time anchor requests to be recorded.</param>
    /// <param name="validator">The request validator injected from DI container.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>A collection of identifiers for the newly created time anchor records.</returns>
    /// <response code="201">Returns the collection of identifiers for created time anchors.</response>
    /// <response code="400">If the request is empty or invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Map to command and execute
        var command = requestList.ToCommand(matchId);
        var result = await _mediator.Send(command, cancellationToken);

        return StatusCode(StatusCodes.Status201Created, result);
    }

    /// <summary>
    /// Permanently removes a specific time anchor record from the match timeline.
    /// </summary>
    /// <remarks>
    /// Allowed for users who may modify the match (tournament owner, Quick Match creator or Global Admin), for both teams.
    /// Match-level access is verified before the anchor lookup so unauthorized callers cannot probe anchor existence.
    /// </remarks>
    /// <param name="matchId">The unique identifier of the match from the route.</param>
    /// <param name="id">The unique identifier of the time anchor to remove.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>An empty response indicating successful processing.</returns>
    /// <response code="204">Indicates successful deletion of the time anchor.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the time anchor or associated match was not found.</response>
    [HttpDelete("{matchId}/anchors/{id}")]
    [ProducesResponseType(StatusCodes.Status204NoContent)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
    [ProducesResponseType(StatusCodes.Status403Forbidden)]
    [ProducesResponseType(StatusCodes.Status404NotFound)]
    public async Task<IActionResult> DeleteTimeAnchor(Guid matchId, Guid id, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Attempting to delete time anchor {Id} from match {MatchId}.", id, matchId);

        // Verify user authorization before destructive changes (and before any anchor lookup)
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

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
    /// <response code="201">Returns the identifier of the incoming player's presence record.</response>
    /// <response code="400">If the request payload is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match was not found or a lineup entry does not belong to the match.</response>
    /// <response code="409">
    /// If the players belong to different teams, the outgoing player is not active, or the presence ID is already used
    /// (including by another match).
    /// </response>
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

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
    /// <response code="204">If the presences were initialized.</response>
    /// <response code="400">If the request payload is invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match was not found or a lineup entry does not belong to the match.</response>
    /// <response code="409">If a business rule or database integrity constraint is violated.</response>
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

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
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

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
    /// Requires match management rights (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the targeted match.</param>
    /// <param name="teamId">The unique identifier of the team whose player analytics are being calculated.</param>
    /// <param name="validator">The FluentValidation instance injected from services to verify parameters.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests during processing.</param>
    /// <returns>An <see cref="IActionResult"/> wrapping the collection of calculated player time-in-match metrics.</returns>
    /// <response code="200">Returns the calculated player time-in-match metrics.</response>
    /// <response code="400">If the route parameters are invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">
    /// If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may),
    /// or the team does not participate in the match.
    /// </response>
    /// <response code="404">If the match was not found.</response>
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/presence/calculate")]
    [ProducesResponseType(StatusCodes.Status200OK, Type = typeof(IEnumerable<PlayerTimeInMatchResponse>))]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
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

        // 2. Authorization: the current user must be allowed to modify the match (NotFoundException if it is missing)
        var match = await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Enforce boundary rules: teamId must belong to either Home or Guest team of the authorized match
        if (!IsTeamParticipant(match, teamId))
        {
            _logger.LogWarning("Access denied: Team {TeamId} does not belong to Match {MatchId} context boundaries.", teamId, matchId);
            return Forbid();
        }

        // 4. Dispatch the core performance analytics query pipeline
        var analyticsResult = await _mediator.Send(new GetPlayersTimeInMatchQuery(matchId, teamId), cancellationToken);

        return Ok(analyticsResult);
    }

    /// <summary>
    /// Calculates the clean and dirty play time performance analytics for match managers.
    /// Requires match management rights (tournament owner, Quick Match creator or Global Admin).
    /// </summary>
    /// <param name="matchId">The unique identifier of the targeted match.</param>
    /// <param name="teamId">The unique identifier of the team whose player analytics are being calculated.</param>
    /// <param name="validator">The FluentValidation instance injected from services to verify parameters.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests during processing.</param>
    /// <returns>An <see cref="IActionResult"/> wrapping the collection of calculated player time-in-match metrics.</returns>
    /// <response code="200">Returns the calculated player time-in-match metrics.</response>
    /// <response code="400">If the route parameters are invalid.</response>
    /// <response code="401">If the user is not authenticated.</response>
    /// <response code="403">If the user may not modify the match (only the tournament owner, the Quick Match creator or a Global Admin may).</response>
    /// <response code="404">If the match was not found.</response>
    [HttpGet("{matchId:guid}/teams/{teamId:guid}/presence/calculate-admin")]
    [ProducesResponseType(StatusCodes.Status200OK, Type = typeof(IEnumerable<PlayerTimeInMatchResponse>))]
    [ProducesResponseType(StatusCodes.Status400BadRequest)]
    [ProducesResponseType(StatusCodes.Status401Unauthorized)]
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

        // 2. Authorization: the current user must be allowed to modify the match
        await EnsureCanManageMatchAsync(matchId, cancellationToken);

        // 3. Dispatch the identical core performance analytics query pipeline
        var analyticsResult = await _mediator.Send(new GetPlayersTimeInMatchQuery(matchId, teamId), cancellationToken);

        return Ok(analyticsResult);
    }

    #endregion

    #region Helper Methods

    /// <summary>
    /// Ensures the current user may modify the match: the tournament owner for official tournaments,
    /// the match creator for JIT Quick Matches, or a Global Admin.
    /// </summary>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <param name="cancellationToken">Cancellation token.</param>
    /// <returns>The authorized match, so callers can reuse it without another database round-trip.</returns>
    /// <exception cref="NotFoundException">Thrown when the match or its tournament does not exist (404 via middleware).</exception>
    /// <exception cref="ForbiddenException">Thrown when the user may not modify the match (403 via middleware).</exception>
    private Task<Match> EnsureCanManageMatchAsync(Guid matchId, CancellationToken cancellationToken)
        => _matchAccessService.EnsureCanManageMatchAsync(this.GetUserId(_auth0Settings), matchId, cancellationToken);

    /// <summary>
    /// Determines whether the team is the home or guest team of the match.
    /// </summary>
    /// <param name="match">The match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <returns><c>true</c> if the team participates in the match; otherwise, <c>false</c>.</returns>
    private static bool IsTeamParticipant(Match match, Guid teamId)
        => teamId == match.HomeTeamId || teamId == match.GuestTeamId;

    /// <summary>
    /// Validates whether the specified team is a participant in the already loaded match.
    /// </summary>
    /// <param name="match">The authorized match.</param>
    /// <param name="teamId">The unique identifier of the team.</param>
    /// <returns>A 400 Bad Request result when the team does not participate in the match; otherwise, <c>null</c>.</returns>
    private BadRequestObjectResult? ValidateTeamParticipation(Match match, Guid teamId)
    {
        if (IsTeamParticipant(match, teamId))
        {
            return null;
        }

        _logger.LogWarning("Access denied: Team {TeamId} is not part of Match {MatchId}.", teamId, match.Id);
        return BadRequest("The specified team is not a participant in this match.");
    }

    #endregion
}