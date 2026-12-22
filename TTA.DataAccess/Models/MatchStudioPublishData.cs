namespace TTA.DataAccess.Models;

/// <summary>
/// The timeline and match metadata written by one atomic match studio publish.
/// </summary>
public record MatchStudioPublishData
{
    /// <summary>
    /// Gets the teams whose stored timeline is replaced. Data of any other team is left untouched.
    /// </summary>
    public required IReadOnlyCollection<Guid> TeamIds { get; init; }

    /// <summary>
    /// Gets the game events of the published teams.
    /// </summary>
    public required IEnumerable<GameEvent> Events { get; init; }

    /// <summary>
    /// Gets the time anchors of the published teams.
    /// </summary>
    public required IEnumerable<TimeAnchor> Anchors { get; init; }

    /// <summary>
    /// Gets the player presences of the published teams.
    /// </summary>
    public required IEnumerable<PlayerPresence> Presences { get; init; }

    /// <summary>
    /// Gets the home team score, or <c>null</c> to keep the stored one. Must be supplied together with <see cref="GuestScore"/>.
    /// </summary>
    public int? HomeScore { get; init; }

    /// <summary>
    /// Gets the guest team score, or <c>null</c> to keep the stored one. Must be supplied together with <see cref="HomeScore"/>.
    /// </summary>
    public int? GuestScore { get; init; }

    /// <summary>
    /// Gets the recorded temperature, or <c>null</c> to keep the stored one.
    /// </summary>
    public double? Temperature { get; init; }

    /// <summary>
    /// Gets the location of the match review video, or <c>null</c> to keep the stored one.
    /// </summary>
    public string? ReviewVideoUrl { get; init; }

    /// <summary>
    /// Gets a value indicating whether the clean time of the published teams is recalculated.
    /// </summary>
    public bool NormalizeTime { get; init; } = true;
}