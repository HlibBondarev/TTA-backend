using TTA.BusinessLogic.Features.GameEvents.Commands;

namespace TTA.BusinessLogic.Features.GameEvents.DTOs;

/// <summary>
/// Data transfer object for updating an existing game event.
/// </summary>
/// <remarks>
/// Coordinates use the canonical landscape contract regardless of the client display orientation:
/// <c>LocationX</c>/<c>LocationY</c> are field percentages (X along the field length toward the opponent goal, Y along the field width),
/// and <c>ShotLocationX</c>/<c>ShotLocationY</c> are shot map SVG canvas percentages (Y measured bottom-up).
/// <c>NormalizedMatchTime</c> is not supplied by the client and is scoped to <c>PeriodNumber</c>. Updates retain the previously stored value until match time normalization runs again.
/// </remarks>
/// <param name="MatchLineupId">The updated match lineup identifier (nullable for team events).</param>
/// <param name="EventDefinitionId">The updated event definition identifier.</param>
/// <param name="PeriodNumber">The updated period number.</param>
/// <param name="IsLeadToGoal">The updated goal lead status.</param>
/// <param name="LocationX">The updated optional position along the field length on a 0.00 to 100.00 percentage scale (0 = own goal line, 100 = opponent goal line, i.e. the direction of attack).</param>
/// <param name="LocationY">The updated optional position along the field width on a 0.00 to 100.00 percentage scale (0 = left sideline, 100 = right sideline, facing the direction of attack).</param>
/// <param name="ShotLocationX">The updated optional horizontal position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, left (0) to right (100).</param>
/// <param name="ShotLocationY">The updated optional vertical position across the full shot map SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up (0 = bottom baseline such as the water surface, 100 = top edge above the crossbar).</param>
public record UpdateGameEventRequest(
    Guid MatchLineupId,
    Guid EventDefinitionId,
    int PeriodNumber,
    bool IsLeadToGoal,
    decimal? LocationX = null,
    decimal? LocationY = null,
    decimal? ShotLocationX = null,
    decimal? ShotLocationY = null);

/// <summary>
/// Mapping extensions for <see cref="UpdateGameEventRequest"/>.
/// </summary>
public static class UpdateGameEventRequestExtensions
{
    /// <summary>
    /// Converts a request DTO to an update command including the match context for validation.
    /// </summary>
    /// <param name="request">The request DTO.</param>
    /// <param name="id">The unique identifier of the event to update.</param>
    /// <param name="matchId">The unique identifier of the match from the route.</param>
    /// <param name="teamId">
    /// The optional team perspective from the route; when set, both the existing and the new lineup entry must belong to this team.
    /// </param>
    /// <returns>A configured <see cref="UpdateGameEventCommand"/>.</returns>
    public static UpdateGameEventCommand ToCommand(this UpdateGameEventRequest request, Guid id, Guid matchId, Guid? teamId = null) => new(
        Id: id,
        MatchId: matchId,
        MatchLineupId: request.MatchLineupId,
        EventDefinitionId: request.EventDefinitionId,
        PeriodNumber: request.PeriodNumber,
        IsLeadToGoal: request.IsLeadToGoal,
        LocationX: request.LocationX,
        LocationY: request.LocationY,
        ShotLocationX: request.ShotLocationX,
        ShotLocationY: request.ShotLocationY,
        TeamId: teamId);
}