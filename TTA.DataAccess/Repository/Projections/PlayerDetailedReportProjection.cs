namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Represents a strong-typed projection for player detailed report events retrieved from the database.
/// </summary>
/// <param name="MatchLineupId">The unique identifier of the match lineup entry.</param>
/// <param name="FirstName">The player's first name.</param>
/// <param name="LastName">The player's last name.</param>
/// <param name="Number">The player's jersey number.</param>
/// <param name="EventId">The unique identifier of the game event, if present.</param>
/// <param name="EventName">The display name of the event definition, if present.</param>
/// <param name="IsPositive">Indicates whether the event is positive or negative, if present.</param>
/// <param name="PeriodNumber">The match period number, if present.</param>
/// <param name="EventTimestamp">The absolute UTC timestamp of the event, if present.</param>
/// <param name="NormalizedMatchTime">The last stored period-scoped normalized clean time, elapsed from the start of the event's <paramref name="PeriodNumber"/> (not match-scoped): 00:00:00 up to the configured period duration. It is updated when match time normalization runs; null when the row has no event.</param>
/// <param name="IsLeadToGoal">Flag indicating if the event led to a goal, if present.</param>
/// <param name="LocationX">The optional position along the field length on a 0.00 to 100.00 percentage scale (0 = own goal line, 100 = opponent goal line, i.e. the direction of attack).</param>
/// <param name="LocationY">The optional position along the field width on a 0.00 to 100.00 percentage scale (0 = left sideline, 100 = right sideline, facing the direction of attack).</param>
/// <param name="ShotLocationX">The optional horizontal position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, left (0) to right (100).</param>
/// <param name="ShotLocationY">The optional vertical position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up (0 = bottom baseline such as the water surface, 100 = top edge above the crossbar).</param>
/// <param name="IsNormalizedTimeLocked">Indicates whether <paramref name="NormalizedMatchTime"/> is authoritative (taken from the official protocol) and is never overwritten by match time normalization; null when the row has no event.</param>
/// <param name="VideoTimeSec">The optional offset of the event in real ("dirty") seconds on the match review video, if present.</param>
public record PlayerDetailedReportProjection(
    Guid MatchLineupId,
    string FirstName,
    string LastName,
    int Number,
    Guid? EventId,
    string? EventName,
    bool? IsPositive,
    int? PeriodNumber,
    DateTime? EventTimestamp,
    TimeSpan? NormalizedMatchTime,
    bool? IsLeadToGoal,
    decimal? LocationX,
    decimal? LocationY,
    decimal? ShotLocationX,
    decimal? ShotLocationY,
    bool? IsNormalizedTimeLocked = null,
    double? VideoTimeSec = null
);