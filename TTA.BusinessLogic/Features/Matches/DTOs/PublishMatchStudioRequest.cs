using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;

namespace TTA.BusinessLogic.Features.Matches.DTOs;

/// <summary>
/// Data transfer object for atomically publishing the reviewed match studio timeline of one or both teams.
/// </summary>
/// <remarks>
/// The stored events, anchors and presences of every team in <paramref name="TeamIds"/> are replaced by the payload.
/// Every payload entity must belong to one of these teams; the data of a team that is not listed is left untouched.
/// </remarks>
/// <param name="TeamIds">The published teams: the home team, the guest team, or both.</param>
/// <param name="Events">The complete collection of game events of the published teams.</param>
/// <param name="Anchors">The complete collection of time anchors of the published teams.</param>
/// <param name="Presences">The complete collection of player presence intervals of the published teams.</param>
/// <param name="HomeScore">The home team score, or <c>null</c> to keep the stored one. Must be supplied together with <paramref name="GuestScore"/>.</param>
/// <param name="GuestScore">The guest team score, or <c>null</c> to keep the stored one. Must be supplied together with <paramref name="HomeScore"/>.</param>
/// <param name="Temperature">The recorded temperature in degrees Celsius, or <c>null</c> to keep the stored one.</param>
/// <param name="ReviewVideoUrl">The location of the match review video (up to 2048 characters), or <c>null</c> to keep the stored one.</param>
/// <param name="NormalizeTime">Indicates whether the clean time of unlocked events of the published teams is recalculated.</param>
public record PublishMatchStudioRequest(
    IReadOnlyList<Guid> TeamIds,
    IEnumerable<CreateGameEventRequest> Events,
    IEnumerable<CreateTimeAnchorRequest> Anchors,
    IEnumerable<CreatePlayerPresenceRequest> Presences,
    int? HomeScore = null,
    int? GuestScore = null,
    double? Temperature = null,
    string? ReviewVideoUrl = null,
    bool NormalizeTime = true);