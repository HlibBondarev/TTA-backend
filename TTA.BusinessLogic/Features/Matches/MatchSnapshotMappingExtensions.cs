using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.DataAccess.Repository.Projections;

namespace TTA.BusinessLogic.Features.Matches;

/// <summary>
/// Maps the database projections shared by the match analysis and match studio snapshots to response DTOs.
/// </summary>
internal static class MatchSnapshotMappingExtensions
{
    /// <summary>
    /// Maps the match context data.
    /// </summary>
    /// <param name="context">The snapshot context projection.</param>
    /// <returns>The match details.</returns>
    public static MatchAnalysisMatchResponse ToMatchResponse(this MatchAnalysisContextProjection context) => new(
        context.MatchId,
        context.TournamentId,
        context.TournamentName,
        context.ScheduledAt,
        context.MatchNumber,
        context.Venue,
        context.Temperature,
        context.HomeScore,
        context.GuestScore,
        context.ReviewVideoUrl);

    /// <summary>
    /// Maps the home team reference.
    /// </summary>
    /// <param name="context">The snapshot context projection.</param>
    /// <returns>The home team.</returns>
    public static MatchAnalysisTeamResponse ToHomeTeamResponse(this MatchAnalysisContextProjection context) =>
        new(context.HomeTeamId, context.HomeTeamName);

    /// <summary>
    /// Maps the guest team reference.
    /// </summary>
    /// <param name="context">The snapshot context projection.</param>
    /// <returns>The guest team.</returns>
    public static MatchAnalysisTeamResponse ToGuestTeamResponse(this MatchAnalysisContextProjection context) =>
        new(context.GuestTeamId, context.GuestTeamName);

    /// <summary>
    /// Maps the sport of the match.
    /// </summary>
    /// <param name="context">The snapshot context projection.</param>
    /// <returns>The sport details.</returns>
    public static MatchAnalysisSportResponse ToSportResponse(this MatchAnalysisContextProjection context) =>
        new(context.SportId, context.SportName, context.SportShortName);

    /// <summary>
    /// Maps the actual sport configuration of the match tournament.
    /// </summary>
    /// <param name="context">The snapshot context projection.</param>
    /// <returns>The sport configuration details.</returns>
    public static MatchAnalysisSportConfigurationResponse ToSportConfigurationResponse(this MatchAnalysisContextProjection context) => new(
        context.ConfigurationId,
        context.UsesCleanTime,
        context.PeriodsCount,
        context.PeriodDurationMinutes,
        context.FieldSize,
        context.RosterLimit,
        context.LineupLimit,
        context.ActivePlayersLimit,
        context.FieldLength,
        context.FieldWidth,
        context.MaxPersonalFouls,
        context.Playground,
        context.ShotMap);

    /// <summary>
    /// Maps the lineup of one team, preserving its order.
    /// </summary>
    /// <param name="lineup">The lineup projections.</param>
    /// <returns>The lineup entries (empty when the team has none).</returns>
    public static IReadOnlyList<MatchAnalysisLineupPlayerResponse> ToLineupResponse(
        this IEnumerable<MatchAnalysisLineupProjection> lineup) =>
        [.. lineup.Select(player => new MatchAnalysisLineupPlayerResponse(
            player.Id,
            player.PlayerRosterId,
            player.FirstName,
            player.LastName,
            player.Number,
            player.PositionId,
            player.PositionName,
            player.PositionShortName,
            player.IsGoalkeeper))];

    /// <summary>
    /// Maps the system-level event definitions, preserving their order.
    /// </summary>
    /// <param name="definitions">The event definition projections.</param>
    /// <returns>The event definitions.</returns>
    public static IReadOnlyList<MatchAnalysisEventDefinitionResponse> ToEventDefinitionsResponse(
        this IEnumerable<MatchAnalysisEventDefinitionProjection> definitions) =>
        [.. definitions.Select(definition => new MatchAnalysisEventDefinitionResponse(
            definition.Id,
            definition.Name,
            definition.ShortName,
            definition.IsPositive,
            definition.IsShot,
            definition.Score,
            definition.FoulImpact,
            definition.PenaltyDurationSeconds,
            definition.IsTeamEvent,
            definition.PossessionChange,
            definition.IsOwnGoal))];

    /// <summary>
    /// Maps the allowed event definition pairs, preserving their order.
    /// </summary>
    /// <param name="pairs">The event definition pair projections.</param>
    /// <returns>The event definition pairs (empty when the sport has none).</returns>
    public static IReadOnlyList<MatchAnalysisEventDefinitionPairResponse> ToEventDefinitionPairsResponse(
        this IEnumerable<MatchAnalysisEventDefinitionPairProjection> pairs) =>
        [.. pairs.Select(pair => new MatchAnalysisEventDefinitionPairResponse(
            pair.FirstEventDefinitionId,
            pair.SecondEventDefinitionId,
            pair.SyncFieldMirrored,
            pair.SyncShotLocation,
            pair.InferByProximity))];
}