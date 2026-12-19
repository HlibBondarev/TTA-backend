using TTA.DataAccess.Models.Base;

namespace TTA.DataAccess.Models;

/// <summary>
/// Represents a specific sport configuration defining game rules, roster limits, and physical field dimensions.
/// </summary>
public class SportConfiguration : IKeyedEntity<Guid>
{
    /// <summary>
    /// Gets or sets the unique identifier for the sport configuration.
    /// </summary>
    public Guid Id { get; set; }

    /// <summary>
    /// Gets or sets the unique identifier of the associated sport entity.
    /// </summary>
    public Guid SportId { get; set; }

    /// <summary>
    /// Gets or sets a value indicating whether the match time calculation utilizes clean time logic (game clock pauses on stoppages).
    /// </summary>
    public bool UsesCleanTime { get; set; }

    /// <summary>
    /// Gets or sets the standard number of periods (e.g., quarters or halves) in a match.
    /// </summary>
    public int PeriodsCount { get; set; }

    /// <summary>
    /// Gets or sets the nominal duration of a single period in minutes.
    /// </summary>
    public int PeriodDurationMinutes { get; set; }

    /// <summary>
    /// Gets or sets the descriptive textual summary of the field dimensions (e.g., "25x20 sq.m.").
    /// </summary>
    public string FieldSize { get; set; } = string.Empty;

    /// <summary>
    /// Gets or sets the maximum allowed number of players registered in a tournament team roster.
    /// </summary>
    public int RosterLimit { get; set; }

    /// <summary>
    /// Gets or sets the maximum allowed number of players entered into a match protocol/lineup.
    /// </summary>
    public int LineupLimit { get; set; }

    /// <summary>
    /// Gets or sets the maximum number of active players allowed simultaneously on the field for a single team during gameplay.
    /// </summary>
    public int ActivePlayersLimit { get; set; }

    /// <summary>
    /// Gets or sets the raw vector SVG string markup for rendering the interactive sport field layout.
    /// </summary>
    /// <remarks>
    /// The layout is the visual counterpart of the canonical landscape field contract used by <c>GameEvent.LocationX</c> and <c>GameEvent.LocationY</c>:
    /// X runs along <see cref="FieldLength"/> from the own goal line (0) to the opponent goal line (100), and Y runs along <see cref="FieldWidth"/>
    /// from the left sideline (0) to the right sideline (100) when facing the direction of attack.
    /// Portrait UIs may rotate the displayed axes by 90 degrees, but persisted coordinates always follow the canonical contract.
    /// </remarks>
    public string Playground { get; set; } = string.Empty;

    /// <summary>
    /// Gets or sets the vector SVG markup string for goal frame target area layout.
    /// </summary>
    /// <remarks>
    /// <c>GameEvent.ShotLocationX</c> and <c>GameEvent.ShotLocationY</c> are percentages of the full SVG canvas defined by this markup:
    /// X runs left (0) to right (100) and Y is measured bottom-up (0 = bottom baseline, 100 = top edge above the crossbar).
    /// The goal mouth bounds depend on the <c>viewBox</c> proportions; for the default water polo <c>viewBox="0 0 615 247.5"</c>,
    /// the goal opening spans X in [25.61%, 74.39%] and Y in [0.00%, 36.36%].
    /// </remarks>
    public string? ShotMap { get; set; }

    /// <summary>
    /// Gets or sets the exact physical length of the playing field in meters.
    /// </summary>
    /// <remarks>
    /// Corresponds to the canonical <c>GameEvent.LocationX</c> axis (0 = own goal line, 100 = opponent goal line).
    /// </remarks>
    public decimal FieldLength { get; set; }

    /// <summary>
    /// Gets or sets the exact physical width of the playing field in meters.
    /// </summary>
    /// <remarks>
    /// Corresponds to the canonical <c>GameEvent.LocationY</c> axis (0 = left sideline, 100 = right sideline when facing the direction of attack).
    /// </remarks>
    public decimal FieldWidth { get; set; }

    /// <summary>
    /// Gets or sets the number of countable personal fouls after which a player is disqualified for the rest of the match, or null when unlimited.
    /// </summary>
    public int? MaxPersonalFouls { get; set; }
}