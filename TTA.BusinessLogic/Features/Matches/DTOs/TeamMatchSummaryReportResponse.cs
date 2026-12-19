namespace TTA.BusinessLogic.Features.Matches.DTOs;

/// <summary>
/// Response data transfer object representing a team match summary report player entry.
/// </summary>
/// <param name="MatchLineupId">The unique identifier of the match lineup entry.</param>
/// <param name="FirstName">The player's first name.</param>
/// <param name="LastName">The player's last name.</param>
/// <param name="Number">The player's jersey number.</param>
/// <param name="Scores">Total score points accumulated by the player from positive events.</param>
/// <param name="PositiveGoalLeadingActions">Total positive actions leading to a goal.</param>
/// <param name="NegativeGoalLeadingActions">Total negative actions leading to a goal against.</param>
/// <param name="TotalPositiveActions">Total positive actions registered.</param>
/// <param name="TotalNegativeActions">Total negative actions registered.</param>
/// <param name="PlayPercentage">
/// The percentage (rounded to 2 decimals) of the nominal duration of the team's played periods that the player spent
/// on the field, computed on the normalized clean-time basis: the player's stoppage-excluded active time of each played
/// period is scaled by K = nominal period duration / total active real duration of the period, summed, and divided by
/// (number of played periods * nominal period duration). It is therefore unaffected by unequal stoppage lengths across
/// periods, and open presences are bounded by the period's PeriodEnd anchor. Returns 0 when the team has no played
/// period (no active segment) or no sport configuration is available.
/// </param>
public record TeamMatchSummaryReportResponse(
    Guid MatchLineupId,
    string FirstName,
    string LastName,
    int Number,
    long Scores,
    int PositiveGoalLeadingActions,
    int NegativeGoalLeadingActions,
    int TotalPositiveActions,
    int TotalNegativeActions,
    double PlayPercentage
);