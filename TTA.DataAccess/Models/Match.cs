using TTA.DataAccess.Models.Base;

namespace TTA.DataAccess.Models;

public class Match : IKeyedEntity<Guid>
{
    public Guid Id { get; set; }
    public Guid TournamentId { get; set; }
    public Guid HomeTeamId { get; set; }
    public Guid GuestTeamId { get; set; }
    public DateTime ScheduledAt { get; set; }
    public string? MatchNumber { get; set; }
    public string? Venue { get; set; }
    public double? Temperature { get; set; }
    public int? HomeScore { get; set; }
    public int? GuestScore { get; set; }
    public DateTime CreatedAt { get; set; }

    /// <summary>
    /// Gets or sets the identifier of the user who created the match as a JIT Quick Match.
    /// It is <c>null</c> for matches scheduled within a tournament, and it is never changed by match updates.
    /// For Quick Matches it is the only non-admin identity allowed to modify the match.
    /// </summary>
    public string? CreatedByUserId { get; set; }

    /// <summary>
    /// Gets or sets the optional location of the stitched review video of the match.
    /// All video offsets of the match timeline (events, time anchors and player presences) are seconds on this video.
    /// </summary>
    public string? ReviewVideoUrl { get; set; }
}
