namespace TTA.DataAccess.Repository;

/// <summary>
/// Dapper parameter names (without the <c>@</c> prefix) used by the SQL statements declared in <see cref="SqlStatements"/>.
/// </summary>
public static class SqlParameters
{
    /// <summary>Parameter name for the entity identifier.</summary>
    public const string Id = "p_id";

    /// <summary>Parameter name for the user identifier.</summary>
    public const string UserId = "p_user_id";

    /// <summary>Parameter name for the match identifier.</summary>
    public const string MatchId = "p_match_id";

    /// <summary>Parameter name for the team identifier.</summary>
    public const string TeamId = "p_team_id";

    /// <summary>Parameter name for the array of team identifiers.</summary>
    public const string TeamIds = "p_team_ids";

    /// <summary>Parameter name for the JSONB array of time anchors.</summary>
    public const string Anchors = "p_anchors";

    /// <summary>Parameter name for the JSONB array of game events.</summary>
    public const string Events = "p_events";

    /// <summary>Parameter name for the JSONB array of player presences.</summary>
    public const string Presences = "p_presences";

    /// <summary>Parameter name for the sport identifier.</summary>
    public const string SportId = "p_sport_id";

    /// <summary>Parameter name for the club identifier.</summary>
    public const string ClubId = "p_club_id";

    /// <summary>Parameter name for the tournament identifier.</summary>
    public const string TournamentId = "p_tournament_id";

    /// <summary>Parameter name for the flag that includes JIT Quick Match tournaments.</summary>
    public const string IncludeJit = "p_include_jit";

    /// <summary>Parameter name for the sport configuration identifier.</summary>
    public const string ConfigurationId = "p_configuration_id";

    /// <summary>Parameter name for the flag indicating that the guest team is tracked.</summary>
    public const string IsGuestTeam = "p_is_guest_team";

    /// <summary>Parameter name for the owner user identifier.</summary>
    public const string OwnerId = "p_owner_id";

    /// <summary>Parameter name for the event definition display name.</summary>
    public const string Name = "p_name";

    /// <summary>Parameter name for the event definition short name.</summary>
    public const string ShortName = "p_short_name";

    /// <summary>Parameter name for the positive-event flag.</summary>
    public const string IsPositive = "p_is_positive";

    /// <summary>Parameter name for the shot-event flag.</summary>
    public const string IsShot = "p_is_shot";

    /// <summary>Parameter name for the event score value.</summary>
    public const string Score = "p_score";

    /// <summary>Parameter name for the foul impact integer value (<c>FoulImpact</c> enum).</summary>
    public const string FoulImpact = "p_foulimpact";

    /// <summary>Parameter name for the penalty duration in seconds.</summary>
    public const string PenaltyDurationSeconds = "p_penaltydurationseconds";

    /// <summary>Parameter name for the team-level event flag.</summary>
    public const string IsTeamEvent = "p_is_team_event";

    /// <summary>Parameter name for the possession change integer value (<c>PossessionChange</c> enum).</summary>
    public const string PossessionChange = "p_possession_change";

    /// <summary>Parameter name for the standalone own goal flag.</summary>
    public const string IsOwnGoal = "p_is_own_goal";

    /// <summary>Parameter name for the offset (seconds) on the review video at which players entered the field.</summary>
    public const string TimeInVideoSec = "p_time_in_video_sec";

    /// <summary>Parameter name for the offset (seconds) on the review video at which players left the field.</summary>
    public const string TimeOutVideoSec = "p_time_out_video_sec";

    /// <summary>Parameter name for the home team score.</summary>
    public const string HomeScore = "p_home_score";

    /// <summary>Parameter name for the guest team score.</summary>
    public const string GuestScore = "p_guest_score";

    /// <summary>Parameter name for the recorded match temperature.</summary>
    public const string Temperature = "p_temperature";

    /// <summary>Parameter name for the location of the match review video.</summary>
    public const string ReviewVideoUrl = "p_review_video_url";

    /// <summary>Parameter name for the flag that runs the match time normalization.</summary>
    public const string NormalizeTime = "p_normalize_time";
}
