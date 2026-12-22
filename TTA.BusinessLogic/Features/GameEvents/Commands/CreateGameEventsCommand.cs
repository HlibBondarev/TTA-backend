using MediatR;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.GameEvents.Commands;

/// <summary>
/// Direct batch command to persist a collection of game events recorded in a match.
/// </summary>
/// <param name="MatchId">The unique identifier of the match context.</param>
/// <param name="Events">Collection of event requests originating from the client.</param>
/// <param name="TeamId">
/// The optional team scope of a team-scoped route. When provided, the database atomically rejects lineups and existing
/// events of other teams; <c>null</c> for match-wide (match manager) requests.
/// </param>
public record CreateGameEventsCommand(
    Guid MatchId,
    IEnumerable<CreateGameEventRequest> Events,
    Guid? TeamId = null) : IRequest<IEnumerable<Guid>>;

/// <summary>
/// Extensions for mapping game event requests directly to domain entities.
/// </summary>
public static class CreateGameEventsCommandExtensions
{
    /// <summary>
    /// Maps a request DTO to a domain entity preserving client-supplied Id, Timestamp (normalized to UTC), field coordinates,
    /// shot coordinates, video timecode, and protocol-locked clean time.
    /// Shared by direct event creation and offline batch synchronization.
    /// </summary>
    /// <param name="req">The request DTO.</param>
    /// <returns>A mapped <see cref="GameEvent"/> domain model.</returns>
    public static GameEvent ToModel(this CreateGameEventRequest req) => new()
    {
        Id = req.Id,
        MatchLineupId = req.MatchLineupId,
        EventDefinitionId = req.EventDefinitionId,
        PeriodNumber = req.PeriodNumber,
        EventTimestamp = req.EventTimestamp.Kind switch
        {
            DateTimeKind.Unspecified => DateTime.SpecifyKind(req.EventTimestamp, DateTimeKind.Utc),
            _ => req.EventTimestamp.ToUniversalTime()
        },
        IsLeadToGoal = req.IsLeadToGoal,
        LocationX = req.LocationX,
        LocationY = req.LocationY,
        ShotLocationX = req.ShotLocationX,
        ShotLocationY = req.ShotLocationY,
        CreatedAt = DateTime.UtcNow,
        NormalizedMatchTime = req.NormalizedMatchTime,
        IsNormalizedTimeLocked = req.IsNormalizedTimeLocked,
        VideoTimeSec = req.VideoTimeSec
    };

    /// <summary>
    /// Maps a collection of request DTOs to domain entities.
    /// </summary>
    public static List<GameEvent> ToModel(this IEnumerable<CreateGameEventRequest> requests)
        => [.. requests.Select(ToModel)];
}