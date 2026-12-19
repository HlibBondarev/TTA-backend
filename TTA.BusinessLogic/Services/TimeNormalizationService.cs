using TTA.BusinessLogic.Services.Api;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Models;
using TTA.DataAccess.Repository.Api;

namespace TTA.BusinessLogic.Services;

/// <summary>
/// Implements the piecewise-linear timeline segment parsing logic to compute match clock scale coefficients.
/// Interacts strictly with the data access layer via <see cref="ITimeAnchorRepository"/>.
/// </summary>
/// <param name="timeAnchorRepository">The repository for retrieving match timeline anchor data.</param>
public class TimeNormalizationService(ITimeAnchorRepository timeAnchorRepository) : ITimeNormalizationService
{
    private readonly ITimeAnchorRepository _timeAnchorRepository = timeAnchorRepository;

    /// <inheritdoc />
    public async Task<double> GetNormalizedTimeCoefficientAsync(
        Guid matchId,
        Guid teamId,
        int periodNumber,
        CancellationToken cancellationToken = default)
    {
        // 1. Fetch the nominal rule configuration from the database via the repository chain
        var nominalDurationMinutes = await _timeAnchorRepository.GetMatchPeriodDurationMinutesAsync(matchId, cancellationToken);
        if (nominalDurationMinutes <= 0)
        {
            throw new InvalidOperationException(
                $"Invalid or missing sport configuration for Match {matchId}. Nominal period duration must be greater than zero.");
        }

        // 2. Fetch the target team's recorded anchors (each team keeps an independent timeline)
        var allAnchors = await _timeAnchorRepository.GetMatchAnchorsAsync(matchId, teamId, cancellationToken);

        // 3. Filter and isolate anchors strictly belonging to the requested period scope.
        // Anchors sharing a timestamp are ordered closing types first, matching public.get_team_period_active_segments.
        var periodAnchors = allAnchors
            .Where(a => a.PeriodNumber == periodNumber)
            .OrderBy(a => a.Timestamp)
            .ThenBy(a => IsSegmentEnd(a.Type) ? 0 : 1)
            .ToList();

        if (periodAnchors.Count < 2)
        {
            throw new InvalidOperationException(
                $"Cannot calculate normalization coefficient for Match {matchId}, Team {teamId}, Period {periodNumber}. Insufficient time anchors recorded.");
        }

        // 4. Piecewise-Linear Timeline Traversal: sum the durations of the active segments only
        var totalEffectiveRealSeconds = SumActiveSegmentSeconds(periodAnchors);

        // 5. Convert accumulated active real seconds to minutes for scaling coefficient alignment
        double totalEffectiveRealMinutes = totalEffectiveRealSeconds / 60.0;

        // 6. Defensive Guard: Prevent division by zero if no active time was recorded
        if (totalEffectiveRealMinutes <= 0)
        {
            throw new InvalidOperationException(
                $"Total effective real duration for Match {matchId}, Team {teamId}, Period {periodNumber} evaluated to zero. Scaling coefficient cannot be computed.");
        }

        // 7. Calculate and return final coefficient: K = NominalMinutes / RealEffectiveMinutes
        return nominalDurationMinutes / totalEffectiveRealMinutes;
    }

    /// <summary>
    /// Sums the real durations of the active segments of a chronologically ordered period timeline.
    /// A segment is a pair of adjacent anchors that opens with <see cref="TimeAnchorType.PeriodStart"/> or
    /// <see cref="TimeAnchorType.StoppageEnd"/>, closes with <see cref="TimeAnchorType.StoppageStart"/> or
    /// <see cref="TimeAnchorType.PeriodEnd"/>, and has a strictly positive duration.
    /// The same contract is implemented in SQL by <c>public.get_team_period_active_segments</c>.
    /// </summary>
    /// <param name="orderedAnchors">The anchors of a single team and period, ordered chronologically.</param>
    /// <returns>The total active (stoppage-excluded) real seconds of the period.</returns>
    private static double SumActiveSegmentSeconds(IReadOnlyList<TimeAnchor> orderedAnchors)
    {
        double totalSeconds = 0;

        for (var i = 0; i < orderedAnchors.Count - 1; i++)
        {
            var currentAnchor = orderedAnchors[i];
            var nextAnchor = orderedAnchors[i + 1];

            if (!IsSegmentStart(currentAnchor.Type) || !IsSegmentEnd(nextAnchor.Type))
            {
                continue;
            }

            var segmentDuration = (nextAnchor.Timestamp - currentAnchor.Timestamp).TotalSeconds;
            if (segmentDuration > 0)
            {
                totalSeconds += segmentDuration;
            }
        }

        return totalSeconds;
    }

    /// <summary>
    /// Determines whether an anchor type opens an active segment (the match clock starts ticking).
    /// </summary>
    /// <param name="type">The anchor type.</param>
    /// <returns><c>true</c> for <see cref="TimeAnchorType.PeriodStart"/> and <see cref="TimeAnchorType.StoppageEnd"/>.</returns>
    private static bool IsSegmentStart(TimeAnchorType type)
        => type is TimeAnchorType.PeriodStart or TimeAnchorType.StoppageEnd;

    /// <summary>
    /// Determines whether an anchor type closes an active segment (the match clock stops).
    /// </summary>
    /// <param name="type">The anchor type.</param>
    /// <returns><c>true</c> for <see cref="TimeAnchorType.PeriodEnd"/> and <see cref="TimeAnchorType.StoppageStart"/>.</returns>
    private static bool IsSegmentEnd(TimeAnchorType type)
        => type is TimeAnchorType.PeriodEnd or TimeAnchorType.StoppageStart;
}