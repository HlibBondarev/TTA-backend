namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Represents a flat typed database projection containing the real ("dirty") active play time
/// spent by a player lineup row in a specific match period, before time normalization.
/// Used to avoid dynamic mapping and guarantee compile-time safety for analytical queries.
/// </summary>
/// <param name="MatchLineupId">The unique database identifier for the player's match lineup record.</param>
/// <param name="PeriodNumber">The specific match period number during which the time was recorded.</param>
/// <param name="DirtySeconds">
/// The real seconds spent on the field during the period's active segments (stoppages excluded), or the raw elapsed
/// presence seconds when the period has no active segment yet. Open presences are bounded by the period's PeriodEnd
/// anchor, or by the current time while the period is still open.
/// </param>
public record PlayersDirtyTimeByPeriodProjection(
    Guid MatchLineupId,
    int PeriodNumber,
    double DirtySeconds
);