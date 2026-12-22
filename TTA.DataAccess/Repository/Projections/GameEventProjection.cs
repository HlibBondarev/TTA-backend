using TTA.DataAccess.Enums;

namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Represents a flat projection of a game event with joined details from definitions and lineups.
/// Used to avoid dynamic mapping and provide compile-time safety for repository queries.
/// </summary>
/// <param name="Id">The unique identifier of the game event.</param>
/// <param name="MatchLineupId">The identifier of the match lineup entry associated with this event.</param>
/// <param name="EventDefinitionId">The identifier of the type of event (e.g., Goal, Card).</param>
/// <param name="EventName">The display name of the event definition.</param>
/// <param name="IsPositive">Indicates whether the event is positive (e.g., a goal) or negative (e.g., a foul).</param>
/// <param name="Score">The score points awarded for this event action.</param>
/// <param name="FoulImpact">The disciplinary impact of the event on the player.</param>
/// <param name="PenaltyDurationSeconds">The team penalty duration in seconds, or null when not time-limited.</param>
/// <param name="PeriodNumber">The match period during which the event occurred (e.g., 1 or 2).</param>
/// <param name="EventTimestamp">The absolute UTC timestamp of when the event was recorded.</param>
/// <param name="NormalizedMatchTime">The elapsed clean time from the start of the event's <paramref name="PeriodNumber"/> (period-scoped, not match-scoped): 00:00:00 up to the configured period duration, computed server-side from the team's period time anchors.</param>
/// <param name="IsLeadToGoal">Flag indicating if this event directly resulted in a goal.</param>
/// <param name="LocationX">The optional position along the field length on a 0.00 to 100.00 percentage scale (0 = own goal line, 100 = opponent goal line, i.e. the direction of attack).</param>
/// <param name="LocationY">The optional position along the field width on a 0.00 to 100.00 percentage scale (0 = left sideline, 100 = right sideline, facing the direction of attack).</param>
/// <param name="ShotLocationX">The optional horizontal position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, left (0) to right (100).</param>
/// <param name="ShotLocationY">The optional vertical position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up (0 = bottom baseline such as the water surface, 100 = top edge above the crossbar).</param>
/// <param name="PlayerName">The name of the player associated with the event, if applicable.</param>
/// <param name="PlayerNumber">The jersey number of the player, if applicable.</param>
/// <param name="TeamId">The unique identifier of the team the player belongs to.</param>
/// <param name="TeamName">The display name of the team.</param>
/// <param name="IsNormalizedTimeLocked">Indicates whether <paramref name="NormalizedMatchTime"/> is authoritative (taken from the official protocol) and is never overwritten by match time normalization.</param>
/// <param name="VideoTimeSec">The optional offset of the event in real ("dirty") seconds on the match review video.</param>
public record GameEventProjection(
    Guid Id,
    Guid MatchLineupId,
    Guid EventDefinitionId,
    string EventName,
    bool IsPositive,
    int Score,
    FoulImpact FoulImpact,
    int? PenaltyDurationSeconds,
    int PeriodNumber,
    DateTime EventTimestamp,
    TimeSpan? NormalizedMatchTime,
    bool IsLeadToGoal,
    decimal? LocationX,
    decimal? LocationY,
    decimal? ShotLocationX,
    decimal? ShotLocationY,
    string? PlayerName,
    int? PlayerNumber,
    Guid? TeamId,
    string? TeamName,
    bool IsNormalizedTimeLocked = false,
    double? VideoTimeSec = null
);