namespace TTA.BusinessLogic.Features.Matches.DTOs;

/// <summary>
/// Data transfer object summarizing a completed match studio publish.
/// </summary>
/// <param name="MatchId">The unique identifier of the published match.</param>
/// <param name="PublishedTeamIds">The teams whose timeline was replaced.</param>
/// <param name="NormalizedTeamIds">The teams whose clean time was recalculated (empty when normalization was skipped).</param>
/// <param name="SyncedEventIds">The identifiers of the published game events.</param>
/// <param name="SyncedAnchorIds">The identifiers of the published time anchors.</param>
/// <param name="SyncedPresenceIds">The identifiers of the published player presences.</param>
/// <param name="HomeScore">The home team score stored after the publish.</param>
/// <param name="GuestScore">The guest team score stored after the publish.</param>
/// <param name="ReviewVideoUrl">The location of the match review video stored after the publish.</param>
public record PublishMatchStudioResponse(
    Guid MatchId,
    IReadOnlyList<Guid> PublishedTeamIds,
    IReadOnlyList<Guid> NormalizedTeamIds,
    IReadOnlyList<Guid> SyncedEventIds,
    IReadOnlyList<Guid> SyncedAnchorIds,
    IReadOnlyList<Guid> SyncedPresenceIds,
    int? HomeScore,
    int? GuestScore,
    string? ReviewVideoUrl);