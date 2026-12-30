namespace TTA.DataAccess.Repository.Projections;

/// <summary>
/// Aggregated database projection of everything required to build a match studio snapshot for both teams of a match.
/// </summary>
/// <param name="Context">The match, teams, sport and actual sport configuration data.</param>
/// <param name="HomeLineup">The lineup of the home team (may be empty).</param>
/// <param name="GuestLineup">The lineup of the guest team (may be empty).</param>
/// <param name="EventDefinitions">Active system-level event definitions of the match sport.</param>
/// <param name="EventDefinitionPairs">The allowed pairs of these event definitions.</param>
public record MatchStudioSnapshotProjection(
    MatchAnalysisContextProjection Context,
    IReadOnlyList<MatchAnalysisLineupProjection> HomeLineup,
    IReadOnlyList<MatchAnalysisLineupProjection> GuestLineup,
    IReadOnlyList<MatchAnalysisEventDefinitionProjection> EventDefinitions,
    IReadOnlyList<MatchAnalysisEventDefinitionPairProjection> EventDefinitionPairs);