using TTA.DataAccess.Models.Base;

namespace TTA.DataAccess.Models;

/// <summary>
/// Represents a player position of a sport.
/// </summary>
public class PlayerPositionDefinition : IKeyedEntity<Guid>
{
    /// <summary>
    /// Gets or sets the unique identifier of the position definition.
    /// </summary>
    public Guid Id { get; set; }

    /// <summary>
    /// Gets or sets the unique identifier of the associated sport.
    /// </summary>
    public Guid SportId { get; set; }

    /// <summary>
    /// Gets or sets the display name of the position.
    /// </summary>
    public string Name { get; set; } = null!;

    /// <summary>
    /// Gets or sets the short code of the position.
    /// </summary>
    public string ShortName { get; set; } = null!;

    /// <summary>
    /// Gets or sets a value indicating whether this is the goalkeeper position of the sport.
    /// </summary>
    public bool IsGoalkeeper { get; set; }
}