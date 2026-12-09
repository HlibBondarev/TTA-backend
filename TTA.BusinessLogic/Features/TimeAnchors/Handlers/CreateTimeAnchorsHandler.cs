using MediatR;
using Microsoft.Extensions.Logging;
using Npgsql;
using TTA.BusinessLogic.Features.TimeAnchors.Commands;
using TTA.Common.Exceptions;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.TimeAnchors.Handlers;

/// <summary>
/// Handles the atomic persistence of a batch of time anchors with state sequence validation.
/// Anchors are scoped by team perspective <c>(MatchId, TeamId)</c>: the home and guest teams keep
/// independent period timelines within the same match.
/// </summary>
/// <param name="timeAnchorRepository">The repository for time anchor data operations.</param>
/// <param name="matchRepository">The repository for validating match existence.</param>
/// <param name="logger">The logger instance for tracking execution flow.</param>
public class CreateTimeAnchorsHandler(
    ITimeAnchorRepository timeAnchorRepository,
    IMatchRepository matchRepository,
    ILogger<CreateTimeAnchorsHandler> logger) : IRequestHandler<CreateTimeAnchorsCommand, IEnumerable<Guid>>
{
    private readonly ITimeAnchorRepository _timeAnchorRepository = timeAnchorRepository;
    private readonly IMatchRepository _matchRepository = matchRepository;
    private readonly ILogger<CreateTimeAnchorsHandler> _logger = logger;

    /// <summary>
    /// Maximum timestamp difference tolerated when an existing anchor identifier is replayed idempotently.
    /// </summary>
    private static readonly TimeSpan IdempotentTimestampTolerance = TimeSpan.FromMilliseconds(1);

    /// <summary>
    /// Validates match existence, team participation, idempotent replays and per-team sequence order,
    /// then persists a batch of time anchors.
    /// </summary>
    /// <param name="request">The command containing batch anchor details and match context.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>A collection of identifiers for the created time anchors.</returns>
    /// <exception cref="NotFoundException">Thrown when the specified match does not exist.</exception>
    /// <exception cref="ConflictException">
    /// Thrown when an anchor references a non-participating team, an existing anchor identifier is reused with
    /// different parameters (including a different team), or state machine transition rules fail.
    /// </exception>
    public async Task<IEnumerable<Guid>> Handle(CreateTimeAnchorsCommand request, CancellationToken cancellationToken)
    {
        var anchorReqs = request.Anchors.ToList();
        _logger.LogInformation("Attempting to create batch of {Count} TimeAnchors for Match {MatchId}.",
            anchorReqs.Count, request.MatchId);

        var match = await _matchRepository.GetByIdAsync(request.MatchId, cancellationToken)
            ?? throw new NotFoundException($"Match with ID {request.MatchId} was not found.");

        var candidateModels = anchorReqs.ToModel(request.MatchId);
        TimeAnchorTeamScopeGuard.EnsureTeamsParticipate(match, candidateModels);

        // Load anchors of both teams so that cross-team identifier collisions are detected
        var existingAnchors = (await _timeAnchorRepository.GetMatchAnchorsAsync(
            request.MatchId,
            cancellationToken: cancellationToken)).ToList();

        EnsureIdempotentReplays(existingAnchors, candidateModels);
        ValidateSequence(MergeTimeline(existingAnchors, candidateModels));

        try
        {
            var results = await _timeAnchorRepository.UpsertAsync(candidateModels, cancellationToken);
            return results.Select(r => r.Id).ToList();
        }
        catch (PostgresException ex) when (ex.SqlState == "P0001")
        {
            _logger.LogWarning(ex, "Time anchor batch creation failed due to database business rule: {Message}", ex.MessageText);
            throw new ConflictException(ex.MessageText, ex);
        }
    }

    /// <summary>
    /// Ensures that candidate anchors reusing an existing identifier are exact (idempotent) replays.
    /// </summary>
    /// <param name="existingAnchors">The anchors already persisted for the match (both teams).</param>
    /// <param name="candidates">The candidate anchors being recorded.</param>
    /// <exception cref="ConflictException">Thrown when an existing identifier is reused with different parameters.</exception>
    private static void EnsureIdempotentReplays(List<TimeAnchor> existingAnchors, List<TimeAnchor> candidates)
    {
        var existingById = existingAnchors.ToDictionary(a => a.Id);
        foreach (var candidate in candidates)
        {
            if (existingById.TryGetValue(candidate.Id, out var existingAnchor) && !IsSameAnchor(existingAnchor, candidate))
            {
                throw new ConflictException($"Time anchor with ID {candidate.Id} already exists with different parameters.");
            }
        }
    }

    /// <summary>
    /// Determines whether two anchors describe the same team-scoped timeline point.
    /// </summary>
    /// <param name="existing">The persisted anchor.</param>
    /// <param name="candidate">The candidate anchor.</param>
    /// <returns><c>true</c> if team, type, period and timestamp (within tolerance) are equal; otherwise, <c>false</c>.</returns>
    private static bool IsSameAnchor(TimeAnchor existing, TimeAnchor candidate)
        => existing.TeamId == candidate.TeamId
           && existing.Type == candidate.Type
           && existing.PeriodNumber == candidate.PeriodNumber
           && (existing.Timestamp - candidate.Timestamp).Duration() <= IdempotentTimestampTolerance;

    /// <summary>
    /// Merges persisted and candidate anchors into a single chronological timeline, with candidates
    /// replacing persisted anchors that share the same identifier. Only persisted anchors of the team
    /// perspectives present in the candidate batch are included, so an invalid stored timeline of a team
    /// that is not being recorded cannot block the request.
    /// </summary>
    /// <param name="existingAnchors">The anchors already persisted for the match (both teams).</param>
    /// <param name="candidates">The candidate anchors being recorded.</param>
    /// <returns>The merged anchors of the candidate teams, ordered by timestamp and identifier.</returns>
    private static List<TimeAnchor> MergeTimeline(List<TimeAnchor> existingAnchors, List<TimeAnchor> candidates)
    {
        var candidateIds = candidates.Select(c => c.Id).ToHashSet();
        var candidateTeams = candidates.Select(c => c.TeamId).ToHashSet();
        return existingAnchors
            .Where(a => candidateTeams.Contains(a.TeamId) && !candidateIds.Contains(a.Id))
            .Concat(candidates)
            .OrderBy(a => a.Timestamp)
            .ThenBy(a => a.Id)
            .ToList();
    }

    /// <summary>
    /// Validates that the full chronological sequence of anchors follows state machine transition rules.
    /// Each team perspective and period pair has an independent state machine.
    /// </summary>
    /// <param name="anchors">The merged anchors of the team perspectives being recorded, ordered by timestamp.</param>
    private static void ValidateSequence(List<TimeAnchor> anchors)
    {
        var periodGroups = anchors.GroupBy(a => (a.TeamId, a.PeriodNumber));
        foreach (var group in periodGroups)
        {
            var state = new PeriodState();
            foreach (var anchor in group)
            {
                state.ApplyTransition(anchor);
            }
        }
    }

    /// <summary>
    /// Encapsulates the period state and validates transitions for incoming time anchors.
    /// </summary>
    private sealed class PeriodState
    {
        public bool IsStarted { get; private set; }
        public bool IsEnded { get; private set; }
        public bool IsStoppageActive { get; private set; }

        public void ApplyTransition(TimeAnchor anchor)
        {
            switch (anchor.Type)
            {
                case TimeAnchorType.PeriodStart:
                    ApplyPeriodStart(anchor.PeriodNumber);
                    break;
                case TimeAnchorType.PeriodEnd:
                    ApplyPeriodEnd(anchor.PeriodNumber);
                    break;
                case TimeAnchorType.StoppageStart:
                    ApplyStoppageStart();
                    break;
                case TimeAnchorType.StoppageEnd:
                    ApplyStoppageEnd();
                    break;
            }
        }

        private void ApplyPeriodStart(int periodNumber)
        {
            if (IsStarted)
                throw new ConflictException($"Period {periodNumber} already started.");
            IsStarted = true;
        }

        private void ApplyPeriodEnd(int periodNumber)
        {
            if (!IsStarted)
                throw new ConflictException($"Cannot end period {periodNumber} before it starts.");
            if (IsEnded)
                throw new ConflictException($"Period {periodNumber} is already finished.");
            if (IsStoppageActive)
                throw new ConflictException("Cannot end period: a stoppage is currently active.");
            IsEnded = true;
        }

        private void ApplyStoppageStart()
        {
            if (!IsStarted || IsEnded)
                throw new ConflictException("Stoppage can only occur during an active period.");
            if (IsStoppageActive)
                throw new ConflictException("Match is already stopped.");
            IsStoppageActive = true;
        }

        private void ApplyStoppageEnd()
        {
            if (!IsStoppageActive)
                throw new ConflictException("Cannot end stoppage: Match was not stopped.");
            IsStoppageActive = false;
        }
    }
}