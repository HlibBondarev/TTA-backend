using MediatR;
using Microsoft.Extensions.Logging;
using Npgsql;
using TTA.BusinessLogic.Features.PlayerPresences.Commands;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.PlayerPresences.Handlers;

/// <summary>
/// Handles the execution of a player substitution.
/// Updates the outgoing player's TimeOut and creates a TimeIn record for the incoming player using client-provided timestamps and IDs.
/// Supports idempotent retries for offline synchronization pipelines.
/// Both lineup entries of a new substitution must belong to the target match and to the same team; an identical replay
/// of an already committed substitution of the same match is resolved before those checks, so it stays idempotent even if
/// a lineup entry was removed afterwards.
/// </summary>
/// <param name="playerPresenceRepository">The repository for player presence data operations.</param>
/// <param name="matchRepository">The repository for validating match existence.</param>
/// <param name="matchLineupRepository">The repository used to verify that lineup entries belong to the target match.</param>
/// <param name="logger">The logger instance for tracking execution flow.</param>
public class SubstitutePlayerHandler(
    IPlayerPresenceRepository playerPresenceRepository,
    IMatchRepository matchRepository,
    IMatchLineupRepository matchLineupRepository,
    ILogger<SubstitutePlayerHandler> logger) : IRequestHandler<SubstitutePlayerCommand, Guid>
{
    /// <summary>
    /// Review video offsets that differ by less than this many seconds count as equal (JSON floating-point noise).
    /// </summary>
    private const double VideoOffsetToleranceSeconds = 0.001;

    private readonly IPlayerPresenceRepository _playerPresenceRepository = playerPresenceRepository;
    private readonly IMatchRepository _matchRepository = matchRepository;
    private readonly IMatchLineupRepository _matchLineupRepository = matchLineupRepository;
    private readonly ILogger<SubstitutePlayerHandler> _logger = logger;

    /// <summary>
    /// Validates the match and active player state, then processes the substitution.
    /// Handles duplicate request replays idempotently when matching IncomingPresenceId is present.
    /// </summary>
    /// <param name="request">The command containing substitution details.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The unique identifier of the incoming player's presence record.</returns>
    /// <exception cref="NotFoundException">Thrown when the match is not found or a lineup entry does not belong to it.</exception>
    /// <exception cref="ConflictException">
    /// Thrown when the players belong to different teams, the outgoing player is not active, the presence ID is reused
    /// with a mismatched payload (including a presence of another match), or DB constraints fail.
    /// </exception>
    public async Task<Guid> Handle(SubstitutePlayerCommand request, CancellationToken cancellationToken)
    {
        _logger.LogInformation("Processing substitution for Match {MatchId}, Period {Period}. Out: {OutId}, In: {InId}",
            request.MatchId, request.PeriodNumber, request.PlayerOutLineupId, request.PlayerInLineupId);

        // 1. Basic existence check
        var match = await _matchRepository.GetByIdAsync(request.MatchId, cancellationToken);
        if (match == null)
        {
            throw new NotFoundException($"Match with ID {request.MatchId} was not found.");
        }

        // 2. Retrieve all match presences to evaluate idempotency and active status (scoped to request.MatchId)
        var allPresences = (await _playerPresenceRepository.GetMatchPresenceAsync(request.MatchId, cancellationToken)).ToList();

        // 3. Idempotency Check: an identical replay of a committed substitution of this match returns the existing presence ID.
        // It runs before the lineup checks, so a replay stays idempotent even if a lineup entry was deleted afterwards.
        var existingPresence = allPresences.FirstOrDefault(p => p.Id == request.IncomingPresenceId);
        if (existingPresence != null)
        {
            return ResolveReplay(existingPresence, request);
        }

        // 3a. A new substitution: both players must belong to this match protocol and to the same team
        // (no cross-match lineup injection)
        await EnsureLineupsBelongToMatchAsync(request, cancellationToken);

        // 4. Find the active presence record for the outgoing player
        var activeOutgoingPresence = allPresences.FirstOrDefault(p =>
            p.MatchLineupId == request.PlayerOutLineupId &&
            p.PeriodNumber == request.PeriodNumber &&
            p.TimeOut == null);

        if (activeOutgoingPresence == null)
        {
            _logger.LogWarning("PlayerOutLineupId {PlayerOutLineupId} is not currently active on the field.", request.PlayerOutLineupId);
            throw new ConflictException("The outgoing player is not currently active on the field in this period.");
        }

        try
        {
            // 5 & 6. Atomically update the outgoing player's record and insert the incoming player's record using client timestamp and ID
            activeOutgoingPresence.TimeOut = request.SubstitutionTime;
            activeOutgoingPresence.TimeOutVideoSec = request.SubstitutionVideoSec;
            var incomingPresence = request.ToModel();

            await _playerPresenceRepository.RecordSubstitutionAsync(activeOutgoingPresence, incomingPresence, cancellationToken);

            _logger.LogInformation("Successfully completed substitution. New presence ID: {PresenceId}", incomingPresence.Id);

            return incomingPresence.Id;
        }
        catch (PostgresException ex) when (ex.SqlState == "23514") // Check constraint violation
        {
            _logger.LogWarning(ex, "Substitution failed: Database check constraint violation for Match {MatchId}.", request.MatchId);
            throw new ConflictException("Substitution time is invalid (e.g., TimeOut occurs before TimeIn).", ex);
        }
        catch (PostgresException ex) when (ex.SqlState == "23503") // Foreign key violation
        {
            _logger.LogWarning(ex, "Substitution failed: Reference violation for Match {MatchId}.", request.MatchId);
            throw new ConflictException("Related record (Match Lineup) no longer exists.", ex);
        }
        catch (PostgresException ex) when (ex.SqlState == "P0001") // Custom PL/pgSQL exception
        {
            _logger.LogWarning(ex, "Substitution failed due to database business rule: {Message}", ex.MessageText);
            throw new ConflictException(ex.MessageText, ex);
        }
    }

    /// <summary>
    /// Resolves a request whose <c>IncomingPresenceId</c> already exists in the match: an identical replay returns the existing
    /// presence ID, while a reuse with different substitution parameters is rejected.
    /// </summary>
    /// <param name="existingPresence">The already persisted presence of the same match with the requested ID.</param>
    /// <param name="request">The substitution command.</param>
    /// <returns>The identifier of the existing presence record.</returns>
    /// <exception cref="ConflictException">Thrown when the presence ID was used with different substitution parameters.</exception>
    private Guid ResolveReplay(PlayerPresence existingPresence, SubstitutePlayerCommand request)
    {
        var isIdenticalReplay = existingPresence.MatchLineupId == request.PlayerInLineupId &&
                                existingPresence.PeriodNumber == request.PeriodNumber &&
                                Math.Abs((existingPresence.TimeIn - request.SubstitutionTime).TotalMilliseconds) < 500 &&
                                IsSameVideoOffset(existingPresence.TimeInVideoSec, request.SubstitutionVideoSec);

        if (!isIdenticalReplay)
        {
            _logger.LogWarning("Mismatched reuse of IncomingPresenceId {IncomingPresenceId} detected.", request.IncomingPresenceId);
            throw new ConflictException($"IncomingPresenceId '{request.IncomingPresenceId}' has already been used with different substitution parameters.");
        }

        _logger.LogInformation("Idempotent replay detected for presence ID {IncomingPresenceId}. Returning existing presence ID.", request.IncomingPresenceId);
        return existingPresence.Id;
    }

    /// <summary>
    /// Compares two optional review video offsets: both must be absent, or both present and equal within the tolerance.
    /// </summary>
    /// <param name="storedSeconds">The offset stored with the existing incoming presence.</param>
    /// <param name="submittedSeconds">The offset submitted with the replayed substitution.</param>
    /// <returns><c>true</c> when the offsets match; otherwise, <c>false</c>.</returns>
    private static bool IsSameVideoOffset(double? storedSeconds, double? submittedSeconds)
    {
        if (storedSeconds is { } stored && submittedSeconds is { } submitted)
        {
            return Math.Abs(stored - submitted) < VideoOffsetToleranceSeconds;
        }

        return storedSeconds is null && submittedSeconds is null;
    }

    /// <summary>
    /// Ensures that both the outgoing and the incoming lineup entries belong to the target match and to the same team.
    /// </summary>
    /// <param name="request">The substitution command.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <exception cref="NotFoundException">Thrown when a lineup entry does not belong to the match.</exception>
    /// <exception cref="ConflictException">Thrown when the lineup entries belong to different teams.</exception>
    private async Task EnsureLineupsBelongToMatchAsync(SubstitutePlayerCommand request, CancellationToken cancellationToken)
    {
        var lineupTeams = (await _matchLineupRepository.GetMatchLineupsAsync(request.MatchId, cancellationToken))
            .ToDictionary(lineup => lineup.Id, lineup => lineup.TeamId);

        if (!lineupTeams.TryGetValue(request.PlayerOutLineupId, out var outgoingTeamId)
            || !lineupTeams.TryGetValue(request.PlayerInLineupId, out var incomingTeamId))
        {
            _logger.LogWarning("Substitution request for Match {MatchId} references lineup entries outside the match. Out: {OutId}, In: {InId}",
                request.MatchId, request.PlayerOutLineupId, request.PlayerInLineupId);
            throw new NotFoundException($"One or more specified player lineup IDs do not belong to Match {request.MatchId}.");
        }

        if (outgoingTeamId != incomingTeamId)
        {
            _logger.LogWarning("Substitution request for Match {MatchId} mixes players of different teams. Out: {OutId}, In: {InId}",
                request.MatchId, request.PlayerOutLineupId, request.PlayerInLineupId);
            throw new ConflictException("The outgoing and incoming players must belong to the same team.");
        }
    }
}
