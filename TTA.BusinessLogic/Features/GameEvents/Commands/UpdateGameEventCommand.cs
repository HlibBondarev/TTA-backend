using MediatR;
using TTA.Common.Extensions;
using TTA.DataAccess.Models;

namespace TTA.BusinessLogic.Features.GameEvents.Commands;

/// <summary>
/// Command to update an existing game event record.
/// </summary>
/// <param name="Id">The unique identifier of the event to update.</param>
/// <param name="MatchId">The unique identifier of the match (from route for validation).</param>
/// <param name="MatchLineupId">The updated match lineup identifier (nullable for team events).</param>
/// <param name="EventDefinitionId">The updated identifier of the event type definition.</param>
/// <param name="PeriodNumber">The updated match period.</param>
/// <param name="IsLeadToGoal">The updated goal lead status.</param>
/// <param name="LocationX">The updated optional X coordinate on the field (0.00 to 100.00 percentage scale).</param>
/// <param name="LocationY">The updated optional Y coordinate on the field (0.00 to 100.00 percentage scale).</param>
/// <param name="ShotLocationX">The updated optional X coordinate on the goal shot map (0.00 to 100.00 percentage scale).</param>
/// <param name="ShotLocationY">The updated optional Y coordinate on the goal shot map (0.00 to 100.00 percentage scale).</param>
/// <param name="TeamId">
/// The optional team perspective (from a team-scoped route). When set, both the event's current lineup entry
/// and the new lineup entry must belong to this team.
/// </param>
/// <param name="VideoTimeSec">The updated offset in seconds on the match review video, or <c>null</c> to keep the stored value.</param>
/// <param name="NormalizedMatchTime">The updated period-scoped clean time, or <c>null</c> to keep the stored value.</param>
/// <param name="IsNormalizedTimeLocked">The updated clean time lock, or <c>null</c> to keep the stored state.</param>
public record UpdateGameEventCommand(
    Guid Id,
    Guid MatchId,
    Guid MatchLineupId,
    Guid EventDefinitionId,
    int PeriodNumber,
    bool IsLeadToGoal,
    decimal? LocationX = null,
    decimal? LocationY = null,
    decimal? ShotLocationX = null,
    decimal? ShotLocationY = null,
    Guid? TeamId = null,
    double? VideoTimeSec = null,
    TimeSpan? NormalizedMatchTime = null,
    bool? IsNormalizedTimeLocked = null) : IRequest<Guid>;

/// <summary>
/// Extensions for mapping UpdateGameEventCommand to domain models.
/// </summary>
public static class UpdateGameEventCommandExtensions
{
    /// <summary>
    /// Updates an existing GameEvent entity with data from the command.
    /// The video timecode, the clean time and its lock keep their stored values when the command omits them.
    /// </summary>
    /// <param name="cmd">The command instance.</param>
    /// <param name="model">The existing model to update.</param>
    /// <returns>The updated GameEvent entity.</returns>
    public static GameEvent SetToModel(this UpdateGameEventCommand cmd, GameEvent model)
    {
        model.MatchLineupId = cmd.MatchLineupId;
        model.EventDefinitionId = cmd.EventDefinitionId;
        model.PeriodNumber = cmd.PeriodNumber;
        model.IsLeadToGoal = cmd.IsLeadToGoal;
        model.LocationX = cmd.LocationX;
        model.LocationY = cmd.LocationY;
        model.ShotLocationX = cmd.ShotLocationX;
        model.ShotLocationY = cmd.ShotLocationY;
        model.VideoTimeSec = cmd.VideoTimeSec ?? model.VideoTimeSec;
        model.NormalizedMatchTime = cmd.NormalizedMatchTime ?? model.NormalizedMatchTime;
        model.IsNormalizedTimeLocked = cmd.IsNormalizedTimeLocked ?? model.IsNormalizedTimeLocked;

        return model;
    }

    /// <summary>
    /// Maps a collection of UpdateGameEventCommand to a list of updated GameEvent entities.
    /// </summary>
    /// <param name="list">Collection of commands.</param>
    /// <param name="models">Collection of existing models.</param>
    /// <returns>A list of updated GameEvent entities.</returns>
    public static List<GameEvent> SetToModel(this IEnumerable<UpdateGameEventCommand> list, IEnumerable<GameEvent> models)
        => list.MapToList(cmd => cmd.SetToModel(models.First(m => m.Id == cmd.Id)));
}