using TTA.DataAccess.Enums;

namespace TTA.BusinessLogic.Features.GameEvents.DTOs;

/// <summary>
/// Response data transfer object representing a game event, 
/// mapped exactly from the 'public.get_match_events' storage function output.
/// </summary>
/// <param name="Id">The unique identifier of the game event record.</param>
/// <param name="MatchLineupId">The identifier of the match lineup entry.</param>
/// <param name="EventDefinitionId">The identifier of the specific event type definition.</param>
/// <param name="EventName">The human-readable name of the event type.</param>
/// <param name="IsPositive">Indicates if the event has a positive impact based on definition.</param>
/// <param name="Score">The score points awarded for this event action.</param>
/// <param name="FoulImpact">The disciplinary impact of the event on the player.</param>
/// <param name="PenaltyDurationSeconds">The temporary team shorthanded penalty duration in clean match seconds, or null when no timed team penalty applies (or when combined with <see cref="FoulImpact.DisqualificationNoSub"/>, indicating the team remains shorthanded until match end).</param>
/// <param name="PeriodNumber">The match period when the event occurred.</param>
/// <param name="EventTimestamp">The UTC timestamp of the event.</param>
/// <param name="NormalizedMatchTime">The elapsed clean time from the start of the event's <paramref name="PeriodNumber"/> (period-scoped, not match-scoped): 00:00:00 up to the configured period duration, computed server-side from the team's period time anchors, or taken from the official protocol when <paramref name="IsNormalizedTimeLocked"/> is <c>true</c>.</param>
/// <param name="IsLeadToGoal">Indicates if the event was a direct lead to a goal.</param>
/// <param name="LocationX">The optional position along the field length on a 0.00 to 100.00 percentage scale (0 = own goal line, 100 = opponent goal line, i.e. the direction of attack).</param>
/// <param name="LocationY">The optional position along the field width on a 0.00 to 100.00 percentage scale (0 = left sideline, 100 = right sideline, facing the direction of attack).</param>
/// <param name="ShotLocationX">The optional horizontal position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, left (0) to right (100).</param>
/// <param name="ShotLocationY">The optional vertical position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up (0 = bottom baseline such as the water surface, 100 = top edge above the crossbar).</param>
/// <param name="PlayerName">The full name of the player (combined first and last name).</param>
/// <param name="PlayerNumber">The jersey number of the player from the match lineup.</param>
/// <param name="TeamId">The unique identifier of the team associated with the event.</param>
/// <param name="TeamName">The name of the team associated with the event.</param>
/// <param name="IsNormalizedTimeLocked">Indicates whether <paramref name="NormalizedMatchTime"/> is authoritative (taken from the official protocol) and is never overwritten by match time normalization.</param>
/// <param name="VideoTimeSec">The optional offset of the event in real ("dirty") seconds on the match review video.</param>
public record GameEventResponse(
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
    double? VideoTimeSec = null);