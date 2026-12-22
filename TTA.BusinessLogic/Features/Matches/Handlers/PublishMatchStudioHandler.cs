using MediatR;
using Microsoft.Extensions.Logging;
using Npgsql;
using TTA.BusinessLogic.Features.GameEvents.Commands;
using TTA.BusinessLogic.Features.Matches.Commands;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.Commands;
using TTA.Common.Exceptions;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Features.Matches.Handlers;

/// <summary>
/// Handles the atomic publish of the match studio timeline of one or both teams.
/// </summary>
/// <param name="matchRepository">The repository for match data operations.</param>
/// <param name="logger">The logger instance for tracking execution flow.</param>
public class PublishMatchStudioHandler(
    IMatchRepository matchRepository,
    ILogger<PublishMatchStudioHandler> logger) : IRequestHandler<PublishMatchStudioCommand, PublishMatchStudioResponse>
{
    private readonly IMatchRepository _matchRepository = matchRepository;
    private readonly ILogger<PublishMatchStudioHandler> _logger = logger;

    /// <summary>
    /// Maps the request to domain models and replaces the timeline of the published teams within one database transaction.
    /// </summary>
    /// <param name="request">The command containing the match identifier and the publish payload.</param>
    /// <param name="cancellationToken">A token to monitor for cancellation requests.</param>
    /// <returns>The identifiers of the published entities and the match metadata stored after the publish.</returns>
    /// <exception cref="NotFoundException">Thrown when the match does not exist.</exception>
    /// <exception cref="ConflictException">Thrown when the payload violates a business rule or a database constraint.</exception>
    public async Task<PublishMatchStudioResponse> Handle(PublishMatchStudioCommand request, CancellationToken cancellationToken)
    {
        var matchId = request.MatchId;
        var data = MapToPublishData(matchId, request.Request);

        _logger.LogInformation("Publishing studio data of match {MatchId} for {TeamCount} team(s).", matchId, data.TeamIds.Count);

        try
        {
            var result = await _matchRepository.PublishMatchStudioDataAsync(matchId, data, cancellationToken);

            _logger.LogInformation(
                "Published studio data of match {MatchId}: {EventCount} events, {AnchorCount} anchors, {PresenceCount} presences.",
                matchId,
                result.SyncedEventIds.Count,
                result.SyncedAnchorIds.Count,
                result.SyncedPresenceIds.Count);

            return new PublishMatchStudioResponse(
                MatchId: matchId,
                PublishedTeamIds: request.Request.TeamIds,
                NormalizedTeamIds: result.NormalizedTeamIds,
                SyncedEventIds: result.SyncedEventIds,
                SyncedAnchorIds: result.SyncedAnchorIds,
                SyncedPresenceIds: result.SyncedPresenceIds,
                HomeScore: result.HomeScore,
                GuestScore: result.GuestScore,
                ReviewVideoUrl: result.ReviewVideoUrl);
        }
        catch (PostgresException ex) when (MapToDomainException(ex, matchId) is { } domainException)
        {
            _logger.LogWarning(ex, "Studio publish of match {MatchId} was rejected with SQLSTATE {SqlState}.", matchId, ex.SqlState);
            throw domainException;
        }
    }

    private static MatchStudioPublishData MapToPublishData(Guid matchId, PublishMatchStudioRequest request) => new()
    {
        TeamIds = request.TeamIds,
        Events = request.Events.ToModel(),
        Anchors = request.Anchors.ToModel(matchId),
        Presences = [.. request.Presences.Select(p => p.ToModel())],
        HomeScore = request.HomeScore,
        GuestScore = request.GuestScore,
        Temperature = request.Temperature,
        ReviewVideoUrl = request.ReviewVideoUrl,
        NormalizeTime = request.NormalizeTime
    };

    /// <summary>
    /// Maps an expected database error to a domain exception.
    /// </summary>
    /// <param name="exception">The database error.</param>
    /// <param name="matchId">The unique identifier of the match.</param>
    /// <returns>The domain exception, or <c>null</c> when the error is unexpected and must propagate unchanged.</returns>
    private static BaseException? MapToDomainException(PostgresException exception, Guid matchId) => exception.SqlState switch
    {
        PostgresErrorCodes.NoDataFound => new NotFoundException($"Match with ID {matchId} was not found.", exception),
        PostgresErrorCodes.RaiseException => new ConflictException(exception.MessageText, exception),
        PostgresErrorCodes.ForeignKeyViolation => new ConflictException(
            "One or more referenced records (Match Lineup, Event Definition, or Team) no longer exist.", exception),
        PostgresErrorCodes.CheckViolation => new ConflictException(
            "One or more entities violate database constraints (e.g., TimeOut earlier than TimeIn).", exception),
        _ => null
    };
}