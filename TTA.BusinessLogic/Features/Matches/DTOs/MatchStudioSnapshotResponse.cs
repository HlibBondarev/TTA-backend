namespace TTA.BusinessLogic.Features.Matches.DTOs;

/// <summary>
/// Sport-agnostic, database-backed snapshot of everything needed to process a match for both teams simultaneously.
/// </summary>
/// <param name="Match">The match context, including the location of its review video.</param>
/// <param name="Teams">The participating teams.</param>
/// <param name="Sport">The sport of the match.</param>
/// <param name="SportConfiguration">The actual sport configuration of the match tournament.</param>
/// <param name="HomeLineup">The lineup of the home team (empty when no lineup entries exist).</param>
/// <param name="GuestLineup">The lineup of the guest team (empty when no lineup entries exist).</param>
/// <param name="EventDefinitions">Active system-level event definitions of the match sport (custom definitions excluded).</param>
/// <param name="EventDefinitionPairs">The allowed pairs of these event definitions with their coordinate sharing rules.</param>
public record MatchStudioSnapshotResponse(
    MatchAnalysisMatchResponse Match,
    MatchStudioTeamsResponse Teams,
    MatchAnalysisSportResponse Sport,
    MatchAnalysisSportConfigurationResponse SportConfiguration,
    IReadOnlyList<MatchAnalysisLineupPlayerResponse> HomeLineup,
    IReadOnlyList<MatchAnalysisLineupPlayerResponse> GuestLineup,
    IReadOnlyList<MatchAnalysisEventDefinitionResponse> EventDefinitions,
    IReadOnlyList<MatchAnalysisEventDefinitionPairResponse> EventDefinitionPairs);

/// <summary>
/// Participating teams of a match studio snapshot.
/// </summary>
/// <param name="Home">The home team.</param>
/// <param name="Guest">The guest team.</param>
public record MatchStudioTeamsResponse(
    MatchAnalysisTeamResponse Home,
    MatchAnalysisTeamResponse Guest);