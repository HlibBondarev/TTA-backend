using TTA.DataAccess.Enums;

namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Data transfer object representing an event definition enriched with user preset state and display order.
/// </summary>
/// <param name="Id">The unique identifier of the event definition.</param>
/// <param name="SportId">The unique identifier of the associated sport.</param>
/// <param name="Name">The display name of the event definition.</param>
/// <param name="ShortName">The abbreviated short name of the event definition.</param>
/// <param name="IsPositive">Indicates whether the event action has a positive statistical impact.</param>
/// <param name="IsShot">Indicates whether the event type requires goal shot target location tracking.</param>
/// <param name="Score">The score points awarded for this event action.</param>
/// <param name="FoulImpact">The disciplinary impact of the event on the player.</param>
/// <param name="PenaltyDurationSeconds">The team penalty duration in seconds, or null when not time-limited.</param>
/// <param name="IsTeamEvent">Indicates whether the event is a team-level event (e.g., a timeout) that is excluded from individual player statistics.</param>
/// <param name="PossessionChange">How the ball possession changes after the event, from the view of the team of the event.</param>
/// <param name="IsOwnGoal">Indicates whether the event is a standalone own goal, whose score counts for the opponent.</param>
/// <param name="IsCustom">Indicates whether this definition is custom user-owned.</param>
/// <param name="IsEnabled">Indicates whether this definition is actively enabled in the user preset.</param>
/// <param name="SortOrder">The display layout sort order index.</param>
public record UserEventDefinitionProjection(
    Guid Id,
    Guid SportId,
    string Name,
    string ShortName,
    bool IsPositive,
    bool IsShot,
    int Score,
    FoulImpact FoulImpact,
    int? PenaltyDurationSeconds,
    bool IsTeamEvent,
    PossessionChange PossessionChange,
    bool IsOwnGoal,
    bool IsCustom,
    bool IsEnabled,
    int SortOrder);
