using TTA.DataAccess.Models.Base;

namespace TTA.DataAccess.Models;

/// <summary>
/// Represents an event that occurred during a match.
/// </summary>
public class GameEvent : IKeyedEntity<Guid>
{
    /// <summary>
    /// Gets or sets the unique identifier for the event.
    /// </summary>
    public Guid Id { get; set; }

    /// <summary>
    /// Gets or sets the match lineup identifier (link to protocol).
    /// </summary>
    public Guid MatchLineupId { get; set; }

    /// <summary>
    /// Gets or sets the event definition identifier.
    /// </summary>
    public Guid EventDefinitionId { get; set; }

    /// <summary>
    /// Gets or sets the period number when the event occurred.
    /// </summary>
    public int PeriodNumber { get; set; }

    /// <summary>
    /// Gets or sets the absolute timestamp of the event.
    /// </summary>
    public DateTime EventTimestamp { get; set; }

    /// <summary>
    /// Gets or sets the normalized (clean) time elapsed from the start of the event's <see cref="PeriodNumber"/>, not from the start of the match.
    /// </summary>
    /// <remarks>
    /// The value ranges from <c>00:00:00</c> up to <c>SportConfiguration.PeriodDurationMinutes</c> and restarts in every period.
    /// Unless <see cref="IsNormalizedTimeLocked"/> is set, it is computed piecewise-linearly from the team's period <c>TimeAnchor</c> segments
    /// and the team's locked events by <c>public.normalize_match_events_time</c>.
    /// </remarks>
    public TimeSpan? NormalizedMatchTime { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether this event leads to a goal (e.g., assist).
    /// </summary>
    public bool IsLeadToGoal { get; set; }

    /// <summary>
    /// Gets or sets the optional position of the event along <c>SportConfiguration.FieldLength</c> on a 0.00 to 100.00 percentage scale.
    /// </summary>
    /// <remarks>
    /// <c>0</c> is the own goal line and <c>100</c> is the opponent goal line (the direction of attack).
    /// Portrait UIs rotate the display axes by 90 degrees when capturing and rendering, but always persist and read this canonical landscape contract.
    /// </remarks>
    public decimal? LocationX { get; set; }

    /// <summary>
    /// Gets or sets the optional position of the event along <c>SportConfiguration.FieldWidth</c> on a 0.00 to 100.00 percentage scale.
    /// </summary>
    /// <remarks>
    /// <c>0</c> is the left sideline and <c>100</c> is the right sideline when facing the direction of attack.
    /// </remarks>
    public decimal? LocationY { get; set; }

    /// <summary>
    /// Gets or sets the optional horizontal position across the full <c>SportConfiguration.ShotMap</c> SVG canvas on a 0.00 to 100.00 percentage scale.
    /// </summary>
    /// <remarks>
    /// <c>0</c> is the left edge and <c>100</c> is the right edge of the canvas. The goal mouth bounds depend on the <c>ShotMap</c> <c>viewBox</c> proportions.
    /// </remarks>
    public decimal? ShotLocationX { get; set; }

    /// <summary>
    /// Gets or sets the optional vertical position across the full <c>SportConfiguration.ShotMap</c> SVG canvas on a 0.00 to 100.00 percentage scale, measured bottom-up.
    /// </summary>
    /// <remarks>
    /// <c>0</c> is the bottom baseline (the water surface in water polo) and <c>100</c> is the top edge above the crossbar.
    /// For the default water polo <c>viewBox="0 0 615 247.5"</c>, the goal opening spans X in [25.61%, 74.39%] and Y in [0.00%, 36.36%].
    /// </remarks>
    public decimal? ShotLocationY { get; set; }

    /// <summary>
    /// Gets or sets the creation timestamp of the record.
    /// </summary>
    public DateTime CreatedAt { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether <see cref="NormalizedMatchTime"/> is authoritative (taken from the official match protocol).
    /// </summary>
    /// <remarks>
    /// Match time normalization never overwrites a locked value and uses it as a control point for the surrounding unlocked events.
    /// A locked event always has a <see cref="NormalizedMatchTime"/>.
    /// </remarks>
    public bool IsNormalizedTimeLocked { get; set; }

    /// <summary>
    /// Gets or sets the optional offset of the event in real ("dirty") seconds on the match review video (<see cref="Match.ReviewVideoUrl"/>).
    /// </summary>
    public double? VideoTimeSec { get; set; }
}
