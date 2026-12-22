using MediatR;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.Matches.Commands;

/// <summary>
/// Command to execute batch synchronization of match timeline entities.
/// </summary>
/// <param name="MatchId">The unique identifier of the target match context.</param>
/// <param name="Request">The batch request containing events, anchors, and presences.</param>
public record SyncMatchBatchCommand(
    Guid MatchId,
    MatchSyncBatchRequest Request) : IRequest<MatchSyncBatchResponse>;

/// <summary>
/// Extension methods for mapping DTOs to domain models during batch sync.
/// Game event and time anchor requests are mapped by the shared
/// <see cref="TTA.BusinessLogic.Features.GameEvents.Commands.CreateGameEventsCommandExtensions"/> and
/// <see cref="TTA.BusinessLogic.Features.TimeAnchors.Commands.CreateTimeAnchorsCommandExtensions"/> extensions.
/// </summary>
public static class SyncMatchBatchCommandExtensions
{
    /// <summary>
    /// Maps a <see cref="CreatePlayerPresenceRequest"/> to a <see cref="PlayerPresence"/> domain model with UTC normalization.
    /// </summary>
    public static PlayerPresence ToModel(this CreatePlayerPresenceRequest req) => new()
    {
        Id = req.Id,
        MatchLineupId = req.MatchLineupId,
        PeriodNumber = req.PeriodNumber,
        TimeIn = req.TimeIn.Kind switch
        {
            DateTimeKind.Unspecified => DateTime.SpecifyKind(req.TimeIn, DateTimeKind.Utc),
            _ => req.TimeIn.ToUniversalTime()
        },
        TimeOut = req.TimeOut.HasValue
            ? req.TimeOut.Value.Kind switch
            {
                DateTimeKind.Unspecified => DateTime.SpecifyKind(req.TimeOut.Value, DateTimeKind.Utc),
                _ => req.TimeOut.Value.ToUniversalTime()
            }
            : null,
        TimeInVideoSec = req.TimeInVideoSec,
        TimeOutVideoSec = req.TimeOutVideoSec
    };
}