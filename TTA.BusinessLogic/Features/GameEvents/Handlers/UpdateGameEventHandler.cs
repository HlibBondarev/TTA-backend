using MediatR;
using Microsoft.Extensions.Logging;
using Npgsql;
using TTA.BusinessLogic.Features.GameEvents.Commands;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.GameEvents.Handlers;

/// <summary>
/// Handles the update of an existing game event with detailed logging and security checks.
/// Both the event's current lineup entry and the new lineup entry must belong to the target match
/// (and to the requested team, when a team scope is given).
/// </summary>
/// <param name="gameEventRepository">The repository for game event data operations.</param>
/// <param name="matchLineupRepository">The repository for validating match lineup entries.</param>
/// <param name="logger">The logger instance for tracking execution flow.</param>
public class UpdateGameEventHandler(
    IGameEventRepository gameEventRepository,
    IMatchLineupRepository matchLineupRepository,
    ILogger<UpdateGameEventHandler> logger) : IRequestHandler<UpdateGameEventCommand, Guid>
{
    private readonly IGameEventRepository _gameEventRepository = gameEventRepository;
    private readonly IMatchLineupRepository _matchLineupRepository = matchLineupRepository;
    private readonly ILogger<UpdateGameEventHandler> _logger = logger;

    /// <summary>
    /// Verifies event existence, match affiliation of both the existing and the new lineup entry,
    /// and the optional team scope before updating the game event record.
    /// </summary>
    /// <param name="request">The command containing updated data and match context.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A task representing the asynchronous operation, containing the identifier of the updated event.</returns>
    /// <exception cref="NotFoundException">Thrown when the game event or match lineup is not found.</exception>
    /// <exception cref="ConflictException">
    /// Thrown when the game event or the selected player does not belong to the target match protocol, or DB rules fail.
    /// </exception>
    /// <exception cref="ForbiddenException">
    /// Thrown when a team scope is requested and the existing or the new lineup entry belongs to another team.
    /// </exception>
    public async Task<Guid> Handle(UpdateGameEventCommand request, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Attempting to update game event {Id} for Match {MatchId}.", request.Id, request.MatchId);

        var existingEvent = await _gameEventRepository.GetByIdAsync(request.Id, cancellationToken);
        if (existingEvent == null)
        {
            _logger.LogWarning("Game event update failed: Event {Id} not found.", request.Id);
            throw new NotFoundException($"Game event with ID {request.Id} was not found.");
        }

        // Lineup entry -> team map of the target match (the original lineup must be read before the model is mutated)
        var lineupTeams = (await _matchLineupRepository.GetMatchLineupsAsync(request.MatchId, cancellationToken))
            .ToDictionary(lineup => lineup.Id, lineup => lineup.TeamId);
        var originalLineupId = existingEvent.MatchLineupId;

        EnsureEventBelongsToMatch(request, originalLineupId, lineupTeams);
        await EnsureLineupBelongsToMatchAsync(request, lineupTeams, cancellationToken);
        EnsureTeamScope(request, originalLineupId, lineupTeams);

        var model = request.SetToModel(existingEvent);

        return await PersistAsync(request, model, cancellationToken);
    }

    /// <summary>
    /// Ensures that the event being updated currently belongs to the target match (prevents cross-match ID hijacking).
    /// </summary>
    /// <param name="request">The update command.</param>
    /// <param name="originalLineupId">The lineup entry the event currently references.</param>
    /// <param name="lineupTeams">The lineup entries of the target match mapped to their teams.</param>
    /// <exception cref="ConflictException">Thrown when the event belongs to another match.</exception>
    private void EnsureEventBelongsToMatch(UpdateGameEventCommand request, Guid originalLineupId, Dictionary<Guid, Guid> lineupTeams)
    {
        if (lineupTeams.ContainsKey(originalLineupId))
        {
            return;
        }

        _logger.LogWarning("Game event update failed: Event {Id} does not belong to Match {MatchId}.", request.Id, request.MatchId);
        throw new ConflictException("The game event does not belong to this match.");
    }

    /// <summary>
    /// Ensures that the new lineup entry exists and belongs to the target match.
    /// </summary>
    /// <param name="request">The update command.</param>
    /// <param name="lineupTeams">The lineup entries of the target match mapped to their teams.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <exception cref="NotFoundException">Thrown when the lineup entry does not exist.</exception>
    /// <exception cref="ConflictException">Thrown when the lineup entry belongs to another match.</exception>
    private async Task EnsureLineupBelongsToMatchAsync(
        UpdateGameEventCommand request,
        Dictionary<Guid, Guid> lineupTeams,
        CancellationToken cancellationToken)
    {
        if (lineupTeams.ContainsKey(request.MatchLineupId))
        {
            return;
        }

        var lineupEntry = await _matchLineupRepository.GetByIdAsync(request.MatchLineupId, cancellationToken);
        if (lineupEntry == null)
        {
            _logger.LogWarning("Game event update failed: MatchLineup {MatchLineupId} not found.", request.MatchLineupId);
            throw new NotFoundException($"Match lineup with ID {request.MatchLineupId} was not found.");
        }

        _logger.LogWarning("Game event update failed: Player {MatchLineupId} is invalid for Match {MatchId}.",
            request.MatchLineupId, request.MatchId);
        throw new ConflictException("The selected player is not part of this match's protocol.");
    }

    /// <summary>
    /// When a team scope is requested, ensures that both the original and the new lineup entry belong to that team.
    /// </summary>
    /// <param name="request">The update command.</param>
    /// <param name="originalLineupId">The lineup entry the event currently references.</param>
    /// <param name="lineupTeams">The lineup entries of the target match mapped to their teams.</param>
    /// <exception cref="ForbiddenException">Thrown when either lineup entry belongs to another team.</exception>
    private void EnsureTeamScope(UpdateGameEventCommand request, Guid originalLineupId, Dictionary<Guid, Guid> lineupTeams)
    {
        if (request.TeamId is not { } teamId)
        {
            return;
        }

        if (lineupTeams[originalLineupId] == teamId && lineupTeams[request.MatchLineupId] == teamId)
        {
            return;
        }

        _logger.LogWarning("Game event update failed: Event {Id} or lineup {MatchLineupId} is outside Team {TeamId} in Match {MatchId}.",
            request.Id, request.MatchLineupId, teamId, request.MatchId);
        throw new ForbiddenException("The game event or the selected player does not belong to the specified team.");
    }

    /// <summary>
    /// Persists the updated game event, translating database rule violations into application exceptions.
    /// </summary>
    /// <param name="request">The update command.</param>
    /// <param name="model">The updated game event model.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifier of the updated game event.</returns>
    private async Task<Guid> PersistAsync(UpdateGameEventCommand request, GameEvent model, CancellationToken cancellationToken)
    {
        try
        {
            var updated = (await _gameEventRepository.UpsertAsync(request.MatchId, [model], request.TeamId, cancellationToken)).FirstOrDefault()
                ?? throw new NotFoundException($"Game event with ID {request.Id} was not found.");

            _logger.LogInformation("Game event {Id} successfully updated for Match {MatchId}.", updated.Id, request.MatchId);
            return updated.Id;
        }
        catch (PostgresException ex) when (ex.SqlState == "23503")
        {
            _logger.LogWarning(ex, "Game event update failed: Reference violation for Match {MatchId}.", request.MatchId);
            throw new ConflictException("Related record (Event Definition or Match Lineup) no longer exists.", ex);
        }
        catch (PostgresException ex) when (ex.SqlState == "P0001")
        {
            _logger.LogWarning(ex, "Game event update failed due to database business rule: {Message}", ex.MessageText);
            throw new ConflictException(ex.MessageText, ex);
        }
    }
}
