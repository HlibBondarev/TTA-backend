namespace TTA.BusinessLogic.Features.PlayerPresences.DTOs;

/// <summary>
/// Represents the calculated performance analytics response containing clean and dirty play times for a specific match lineup record.
/// </summary>
/// <param name="MatchLineupId">The unique database reference identifier for the player's match lineup record.</param>
/// <param name="CleanTimeInMatch">
/// The normalized clean playing time: the sum over periods of the player's active on-field seconds multiplied by the
/// period coefficient K = nominal period duration / total active real duration of the period (team-scoped anchors).
/// A player on the field for the whole of every played period gets exactly the nominal match duration
/// (e.g. 00:32:00 for 4 periods of 8 minutes), regardless of the length of the stoppages.
/// Periods without a computable coefficient fall back to the unscaled active time.
/// </param>
/// <param name="DirtyTimeInMatch">
/// The real (wall-clock) active time spent on the field before normalization: the overlap between the player's
/// presence intervals and the active segments of each period, so stoppages (StoppageStart..StoppageEnd) are excluded.
/// An open presence (no time-out) is bounded by the period's PeriodEnd anchor, or by the current time while the
/// period is still open. Periods without active segments yet fall back to the raw elapsed presence time.
/// </param>
public record PlayerTimeInMatchResponse(
    Guid MatchLineupId,
    TimeSpan CleanTimeInMatch,
    TimeSpan DirtyTimeInMatch
);