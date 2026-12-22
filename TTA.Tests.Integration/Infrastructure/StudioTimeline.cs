using Dapper;
using TTA.BusinessLogic.Features.GameEvents.DTOs;
using TTA.BusinessLogic.Features.Matches.DTOs;
using TTA.BusinessLogic.Features.PlayerPresences.DTOs;
using TTA.BusinessLogic.Features.TimeAnchors.DTOs;
using TTA.DataAccess.Enums;
using TTA.DataAccess.Repository.Base;

namespace TTA.Tests.Integration.Infrastructure;

/// <summary>
/// The studio timeline of one team: a first period of 460 real seconds with a stoppage between seconds 200 and 260
/// (400 active seconds scaled to 480 clean seconds), one protocol-locked event, one open-play event and one presence.
/// </summary>
/// <param name="TeamId">The team.</param>
/// <param name="LineupId">The lineup entry of the team that acts in the timeline.</param>
/// <param name="Locked">The event whose clean time is locked by the protocol.</param>
/// <param name="OpenPlay">The event whose clean time is interpolated.</param>
/// <param name="Anchors">The time anchors of the first period.</param>
/// <param name="Presence">The presence of the lineup entry during the first period.</param>
public sealed record StudioTimeline(
    Guid TeamId,
    Guid LineupId,
    CreateGameEventRequest Locked,
    CreateGameEventRequest OpenPlay,
    IReadOnlyList<CreateTimeAnchorRequest> Anchors,
    CreatePlayerPresenceRequest Presence)
{
    /// <summary>
    /// The offset of the period start on the review video.
    /// </summary>
    public const double VideoOffsetSeconds = 12.5;

    /// <summary>
    /// Creates the home timeline: locked at active second 100 with clean second 150, open play at active second 150 (clean second 205).
    /// </summary>
    /// <param name="seed">The seeded match.</param>
    /// <returns>The timeline of the home team.</returns>
    public static StudioTimeline Home(MatchTimelineSeed seed) =>
        Create(seed, seed.HomeTeamId, seed.HomeLineupId, lockedAt: 100, lockedClean: 150, openPlayAt: 150);

    /// <summary>
    /// Creates the guest timeline: locked at active second 240 with clean second 300, open play at active second 100 (clean second 125).
    /// </summary>
    /// <param name="seed">The seeded match.</param>
    /// <returns>The timeline of the guest team.</returns>
    public static StudioTimeline Guest(MatchTimelineSeed seed) =>
        Create(seed, seed.GuestTeamId, seed.GuestLineupId, lockedAt: 300, lockedClean: 300, openPlayAt: 100);

    /// <summary>
    /// Creates an unlocked event.
    /// </summary>
    /// <param name="lineupId">The lineup entry of the event.</param>
    /// <param name="definitionId">The event definition.</param>
    /// <param name="offsetSeconds">The offset from the period start in real seconds.</param>
    /// <param name="periodNumber">The period of the event.</param>
    /// <returns>The event request.</returns>
    public static CreateGameEventRequest CreateEvent(Guid lineupId, Guid definitionId, double offsetSeconds, int periodNumber = 1) => new(
        Guid.NewGuid(), lineupId, definitionId, periodNumber, MatchTimelineSeed.PeriodStart.AddSeconds(offsetSeconds), false,
        VideoTimeSec: VideoOffsetSeconds + offsetSeconds);

    /// <summary>
    /// Creates a publish request for the given teams without match metadata.
    /// </summary>
    /// <param name="timelines">The timelines to publish.</param>
    /// <returns>The publish request.</returns>
    public static PublishMatchStudioRequest ToRequest(params StudioTimeline[] timelines) => new(
        [.. timelines.Select(t => t.TeamId)],
        [.. timelines.SelectMany(t => new[] { t.Locked, t.OpenPlay })],
        [.. timelines.SelectMany(t => t.Anchors)],
        [.. timelines.Select(t => t.Presence)]);

    /// <summary>
    /// Reads every stored event, anchor, presence and match of the database as JSON, so that two states can be compared exactly.
    /// </summary>
    /// <param name="factory">The connection factory of the test database.</param>
    /// <param name="teamId">Restricts the events, anchors and presences to one team and leaves the matches out.</param>
    /// <returns>The stored rows in a stable order.</returns>
    public static async Task<IReadOnlyList<string>> ReadStoredStateAsync(IDbConnectionFactory factory, Guid? teamId = null)
    {
        const string sql = @"
            SELECT rows.content FROM (
                SELECT to_jsonb(ge)::text AS content
                FROM public.gameevents ge
                JOIN public.matchlineups ml ON ml.id = ge.matchlineupid
                JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
                WHERE @teamId::uuid IS NULL OR pr.teamid = @teamId
                UNION ALL
                SELECT to_jsonb(pp)::text
                FROM public.playerpresences pp
                JOIN public.matchlineups ml ON ml.id = pp.matchlineupid
                JOIN public.playerrosters pr ON pr.id = ml.playerrosterid
                WHERE @teamId::uuid IS NULL OR pr.teamid = @teamId
                UNION ALL
                SELECT to_jsonb(ta)::text FROM public.timeanchors ta WHERE @teamId::uuid IS NULL OR ta.teamid = @teamId
                UNION ALL
                SELECT to_jsonb(m)::text FROM public.matches m WHERE @teamId::uuid IS NULL
            ) rows
            ORDER BY rows.content;";

        using var conn = factory.CreateConnection();
        return (await conn.QueryAsync<string>(sql, new { teamId })).AsList();
    }

    private static StudioTimeline Create(
        MatchTimelineSeed seed, Guid teamId, Guid lineupId, double lockedAt, double lockedClean, double openPlayAt)
    {
        var start = MatchTimelineSeed.PeriodStart;

        return new StudioTimeline(
            teamId,
            lineupId,
            CreateEvent(lineupId, seed.EventDefinitionId, lockedAt) with
            {
                NormalizedMatchTime = TimeSpan.FromSeconds(lockedClean),
                IsNormalizedTimeLocked = true
            },
            CreateEvent(lineupId, seed.EventDefinitionId, openPlayAt),
            [
                CreateAnchor(teamId, TimeAnchorType.PeriodStart, 0),
                CreateAnchor(teamId, TimeAnchorType.StoppageStart, 200),
                CreateAnchor(teamId, TimeAnchorType.StoppageEnd, 260),
                CreateAnchor(teamId, TimeAnchorType.PeriodEnd, 460)
            ],
            new CreatePlayerPresenceRequest(
                Guid.NewGuid(), lineupId, 1, start, start.AddSeconds(460), VideoOffsetSeconds, VideoOffsetSeconds + 460));
    }

    private static CreateTimeAnchorRequest CreateAnchor(Guid teamId, TimeAnchorType type, double offsetSeconds) => new(
        Guid.NewGuid(), teamId, 1, type, MatchTimelineSeed.PeriodStart.AddSeconds(offsetSeconds), VideoOffsetSeconds + offsetSeconds);
}