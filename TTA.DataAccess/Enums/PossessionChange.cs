namespace TTA.DataAccess.Enums;

/// <summary>
/// Describes how the ball possession changes after an event, from the view of the team of the event.
/// Persisted as an integer in the <c>eventdefinitions.possessionchange</c> column (valid range 0 to 2).
/// </summary>
public enum PossessionChange
{
    /// <summary>
    /// The event itself does not decide who has the ball afterwards (e.g., a shot, an assist, an exclusion).
    /// </summary>
    None = 0,

    /// <summary>
    /// The team of the event has the ball after the event (e.g., a steal or a won sprint).
    /// </summary>
    Gained = 1,

    /// <summary>
    /// The opponent has the ball after the event (e.g., a turnover, a bad pass or an offensive foul).
    /// </summary>
    Lost = 2
}
