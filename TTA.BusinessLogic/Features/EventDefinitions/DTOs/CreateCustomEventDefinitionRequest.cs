using TTA.DataAccess.Enums;

namespace TTA.BusinessLogic.Features.EventDefinitions.DTOs;

/// <summary>
/// Request data transfer object for creating a custom user-owned event definition.
/// </summary>
/// <param name="Id">The client-generated unique identifier of the custom event definition.</param>
/// <param name="Name">The display name of the custom event definition.</param>
/// <param name="ShortName">The abbreviated short code of the custom event definition.</param>
/// <param name="IsPositive">Indicates whether the custom event action has a positive statistical impact.</param>
/// <param name="IsShot">Indicates whether the custom event action requires goal shot target location tracking.</param>
/// <param name="Score">The score points awarded for this custom event action.</param>
/// <param name="FoulImpact">The disciplinary impact of the custom event on the player.</param>
/// <param name="PenaltyDurationSeconds">The optional team penalty duration in seconds; must be greater than zero when provided.</param>
/// <param name="IsTeamEvent">Indicates whether the custom event is a team-level event (e.g., a timeout) that is excluded from individual player statistics; defaults to false.</param>
/// <param name="PossessionChange">How the ball possession changes after the custom event, from the view of the team of the event; defaults to none.</param>
/// <param name="IsOwnGoal">Indicates whether the custom event is a standalone own goal, whose score counts for the opponent; requires a negative event with a score greater than zero and defaults to false.</param>
public record CreateCustomEventDefinitionRequest(
    Guid Id,
    string Name,
    string ShortName,
    bool IsPositive,
    bool IsShot = false,
    int Score = 0,
    FoulImpact FoulImpact = FoulImpact.None,
    int? PenaltyDurationSeconds = null,
    bool IsTeamEvent = false,
    PossessionChange PossessionChange = PossessionChange.None,
    bool IsOwnGoal = false);