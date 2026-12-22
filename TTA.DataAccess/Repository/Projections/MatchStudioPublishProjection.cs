namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Projection of the summary returned by the atomic match studio publish.
/// </summary>
public record MatchStudioPublishProjection
{
    /// <summary>
    /// Gets the identifiers of the published game events.
    /// </summary>
    public IReadOnlyList<Guid> SyncedEventIds { get; init; } = [];

    /// <summary>
    /// Gets the identifiers of the published time anchors.
    /// </summary>
    public IReadOnlyList<Guid> SyncedAnchorIds { get; init; } = [];

    /// <summary>
    /// Gets the identifiers of the published player presences.
    /// </summary>
    public IReadOnlyList<Guid> SyncedPresenceIds { get; init; } = [];

    /// <summary>
    /// Gets the identifiers of the teams whose clean time was recalculated (empty when normalization was skipped).
    /// </summary>
    public IReadOnlyList<Guid> NormalizedTeamIds { get; init; } = [];

    /// <summary>
    /// Gets the home team score stored after the publish.
    /// </summary>
    public int? HomeScore { get; init; }

    /// <summary>
    /// Gets the guest team score stored after the publish.
    /// </summary>
    public int? GuestScore { get; init; }

    /// <summary>
    /// Gets the location of the match review video stored after the publish.
    /// </summary>
    public string? ReviewVideoUrl { get; init; }
}