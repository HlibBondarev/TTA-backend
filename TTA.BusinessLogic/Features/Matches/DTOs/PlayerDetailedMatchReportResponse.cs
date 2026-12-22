namespace TTA.BusinessLogic.Features.Matches.DTOs;

/// <summary>
/// Response data transfer object representing a player's detailed match report, including player info and event chronologies.
/// </summary>
/// <param name="FirstName">The player's first name.</param>
/// <param name="LastName">The player's last name.</param>
/// <param name="Number">The player's jersey number.</param>
/// <param name="Events">The chronological collection of recorded player events.</param>
public record PlayerDetailedMatchReportResponse(
    string FirstName,
    string LastName,
    int Number,
    IEnumerable<PlayerDetailedEventResponse> Events
);

/// <summary>
/// Represents an individual event entry within a player's detailed match report.
/// </summary>
/// <param name="EventName">The name of the event definition.</param>
/// <param name="IsPositive">Indicates whether the event is positive or negative.</param>
/// <param name="PeriodNumber">The period number during which the event occurred.</param>
/// <param name="EventTimestamp">The absolute UTC timestamp of the event.</param>
/// <param name="NormalizedMatchTime">The elapsed clean time from the start of the event's <paramref name="PeriodNumber"/> (period-scoped, not match-scoped): 00:00:00 up to the configured period duration, computed server-side from the team's period time anchors, or taken from the official protocol when <paramref name="IsNormalizedTimeLocked"/> is <c>true</c>.</param>
/// <param name="IsLeadToGoal">Indicates whether the event led to a goal.</param>
/// <param name="LocationX">The optional position along the field length on a 0.00 to 100.00 percentage scale (0 = own goal line, 100 = opponent goal line, i.e. the direction of attack).</param>
/// <param name="LocationY">The optional position along the field width on a 0.00 to 100.00 percentage scale (0 = left sideline, 100 = right sideline, facing the direction of attack).</param>
/// <param name="ShotLocationX">The optional horizontal position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, left (0) to right (100).</param>
/// <param name="ShotLocationY">The optional vertical position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up (0 = bottom baseline such as the water surface, 100 = top edge above the crossbar).</param>
/// <param name="IsNormalizedTimeLocked">Indicates whether <paramref name="NormalizedMatchTime"/> is authoritative (taken from the official protocol) and is never overwritten by match time normalization.</param>
/// <param name="VideoTimeSec">The optional offset of the event in real ("dirty") seconds on the match review video.</param>
public record PlayerDetailedEventResponse(
    string EventName,
    bool IsPositive,
    int PeriodNumber,
    DateTime EventTimestamp,
    TimeSpan? NormalizedMatchTime,
    bool IsLeadToGoal,
    decimal? LocationX,
    decimal? LocationY,
    decimal? ShotLocationX,
    decimal? ShotLocationY,
    bool IsNormalizedTimeLocked = false,
    double? VideoTimeSec = null
);